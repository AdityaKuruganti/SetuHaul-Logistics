"""Resource monitor: every INTERVAL_S append one sample to out_dir/resources.jsonl until `stop` is set.

Sample: {"t", "containers": [{"name","cpu_pct","mem_mb","mem_pct"}], "pg": {"total","active","idle_in_tx","waiting_lock"},
         "lock_waits": [{"pid","mode","locktype","relation","waiting_s"}]}
Never raises: any failure becomes an event ("monitor_error") and the loop carries on.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

INTERVAL_S = 5.0
_DOCKER_FALLBACK = r"C:\Users\KURUGANTI's\AppData\Local\Programs\DockerDesktop\resources\bin"
_UNIT = {"b": 1 / 1048576, "kib": 1 / 1024, "kb": 1 / 1000 * 0.95367, "mib": 1.0, "mb": 0.95367, "gib": 1024.0, "gb": 976.56}


def find_docker() -> str | None:
    exe = shutil.which("docker")
    if exe:
        return exe
    for d in (os.environ.get("DOCKER_BIN"), _DOCKER_FALLBACK, "/c/Users/KURUGANTI's/AppData/Local/Programs/DockerDesktop/resources/bin"):
        if d and (Path(d) / "docker.exe").exists():
            return str(Path(d) / "docker.exe")
    return None


def parse_mem_mb(text_: str) -> float:
    """'123.4MiB / 7.6GiB' -> 123.4 (MiB used)."""
    m = re.match(r"\s*([\d.]+)\s*([A-Za-z]+)", text_ or "")
    if not m:
        return 0.0
    return round(float(m.group(1)) * _UNIT.get(m.group(2).lower(), 1.0), 1)


def _pct(s: str) -> float:
    try:
        return float(str(s).strip().rstrip("%"))
    except ValueError:
        return 0.0


def docker_sample(project: str) -> list[dict]:
    exe = find_docker()
    if not exe:
        raise RuntimeError("docker executable not found")
    ids = subprocess.run([exe, "ps", "-q", "--filter", f"label=com.docker.compose.project={project}"],
                         capture_output=True, text=True, timeout=20, check=True).stdout.split()
    if not ids:
        return []
    out = subprocess.run([exe, "stats", "--no-stream", "--format", "{{json .}}", *ids],
                         capture_output=True, text=True, timeout=40, check=True).stdout
    rows = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        d = json.loads(line)
        rows.append({"name": d.get("Name"), "cpu_pct": _pct(d.get("CPUPerc", "0")), "mem_mb": parse_mem_mb(d.get("MemUsage", "")),
                     "mem_pct": _pct(d.get("MemPerc", "0"))})
    return rows


def pg_sample(engine, dbname: str) -> tuple[dict, list[dict]]:
    with engine.connect() as conn:
        r = conn.execute(text("""SELECT count(*) AS total,
                                        count(*) FILTER (WHERE state = 'active') AS active,
                                        count(*) FILTER (WHERE state LIKE 'idle in transaction%') AS idle_in_tx,
                                        count(*) FILTER (WHERE wait_event_type = 'Lock') AS waiting_lock
                                 FROM pg_stat_activity WHERE datname = :d"""), {"d": dbname}).one()
        waits = conn.execute(text("""SELECT l.pid, l.mode, l.locktype, coalesce(c.relname, '') AS rel,
                                            extract(epoch FROM (now() - a.query_start))::float AS waiting_s
                                     FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
                                     LEFT JOIN pg_class c ON c.oid = l.relation
                                     WHERE NOT l.granted AND a.datname = :d"""), {"d": dbname}).all()
    return ({"total": r.total, "active": r.active, "idle_in_tx": r.idle_in_tx, "waiting_lock": r.waiting_lock},
            [{"pid": w[0], "mode": w[1], "locktype": w[2], "relation": w[3], "waiting_s": round(w[4] or 0, 2)} for w in waits])


async def run(ctx, rec, stop: asyncio.Event, interval: float = INTERVAL_S) -> None:
    path = Path(ctx.out_dir) / "resources.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    dbname = make_url(ctx.db_url).database
    engine = None
    try:
        engine = create_engine(ctx.db_url, pool_size=1, max_overflow=0, pool_pre_ping=True)
    except Exception as exc:  # noqa: BLE001
        _err(rec, "pg_engine", exc)
    try:
        while not stop.is_set():
            sample: dict = {"t": datetime.now(timezone.utc).isoformat()}
            try:
                sample["containers"] = await asyncio.to_thread(docker_sample, ctx.compose_project)
            except Exception as exc:  # noqa: BLE001
                sample["containers"] = []
                _err(rec, "docker_stats", exc)
            if engine is not None:
                try:
                    sample["pg"], sample["lock_waits"] = await asyncio.to_thread(pg_sample, engine, dbname)
                except Exception as exc:  # noqa: BLE001
                    _err(rec, "pg_stat_activity", exc)
            try:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(sample) + "\n")
            except Exception as exc:  # noqa: BLE001
                _err(rec, "write", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
    finally:
        if engine is not None:
            engine.dispose()


def _err(rec, where: str, exc: Exception) -> None:
    try:
        rec.event("monitor_error", where=where, error=f"{type(exc).__name__}: {str(exc)[:160]}")
    except Exception:  # noqa: BLE001 - the monitor must never crash
        pass
