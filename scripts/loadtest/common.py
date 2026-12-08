"""Shared contract for the load-test actors (asyncio + httpx). Passwords never go into ctx JSON files: they are read
from env LOADTEST_OPS_PASSWORD (all ops users share it) or scripts/loadtest/.secrets.json (gitignored):
{"ops_password": "...", "admin_user": "...", "admin_password": "..."}."""
from __future__ import annotations

import asyncio
import json
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RESULTS = ROOT / "docs" / "loadtest" / "results"
SECRETS = Path(__file__).parent / ".secrets.json"
DB_URL = "postgresql+psycopg://setuhaul:setuhaul@localhost:5543/setuhaul_load_test"


def secrets() -> dict:
    try:
        return json.loads(SECRETS.read_text())
    except FileNotFoundError:
        return {}


@dataclass
class Order:
    order_id: str          # order_reference, e.g. LT-000001
    shipment_id: str
    tracking_id: str
    handover_code: str
    truck: str             # registration number
    facility_id: str
    driver_id: str


@dataclass
class Ctx:
    web_url: str = "http://localhost:8200"
    api_url: str = "http://localhost:8201"
    db_url: str = DB_URL
    run_id: str = ""
    run_label: str = "A"
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    out_dir: Path = RESULTS
    orders: list[Order] = field(default_factory=list)
    ops_users: list[tuple[str, str]] = field(default_factory=list)  # (username, password); role OPS
    compose_project: str = "loadstk"

    def save(self, path) -> None:
        d = asdict(self)
        d["started_at"] = self.started_at.isoformat()
        d["out_dir"] = str(self.out_dir)
        d["ops_users"] = [u for u, _ in self.ops_users]  # usernames only
        Path(path).write_text(json.dumps(d, indent=1))

    @classmethod
    def load(cls, path) -> "Ctx":
        d = json.loads(Path(path).read_text())
        pw = os.environ.get("LOADTEST_OPS_PASSWORD") or secrets().get("ops_password", "")
        c = cls(**{**d, "started_at": datetime.fromisoformat(d["started_at"]), "out_dir": Path(d["out_dir"]),
                   "orders": [Order(**o) for o in d["orders"]],
                   "ops_users": [(u, pw) for u in d["ops_users"]]})
        return c


class Recorder:
    """Thread/async safe JSONL appender. record(): one request. event(): a milestone or notable happening."""

    def __init__(self, out_dir: Path):
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._req = open(self.out_dir / "requests.jsonl", "a", encoding="utf-8")
        self._evt = open(self.out_dir / "events.jsonl", "a", encoding="utf-8")

    def _write(self, f, row: dict) -> None:
        line = json.dumps(row, default=str)
        with self._lock:
            f.write(line + "\n")
            f.flush()

    def record(self, kind: str, ms: float, status, **tags) -> None:
        self._write(self._req, {"t": datetime.now(timezone.utc).isoformat(), "kind": kind, "ms": round(ms, 1),
                                "status": status, **tags})

    def event(self, name: str, **tags) -> None:
        self._write(self._evt, {"t": datetime.now(timezone.utc).isoformat(), "event": name, **tags})

    def close(self) -> None:
        self._req.close()
        self._evt.close()
