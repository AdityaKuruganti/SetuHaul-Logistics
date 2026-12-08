"""Prepare the load DB and seed the orders over real HTTP. Idempotent for the DB tweaks; orders get fresh ids per run.

  python -m scripts.loadtest.setup --orders 100 --label A

Steps: (1) load-DB-only capacity setup (facility hours to 23:59, extra STANDARD docks, slots for 3 days);
(2) ops users (2x OPS + 1 OPS_LEAD admin) created once, passwords kept in scripts/loadtest/.secrets.json;
(3) drivers + vehicles + orders imported through /api/v1/ops/imports/*; (4) handover codes and tracking ids issued
through the ops API; (5) ctx file written. Nothing here touches DB `setuhaul`."""
from __future__ import annotations

import argparse
import json
import random
import secrets as pysecrets
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from sqlalchemy import create_engine, text

from scripts.loadtest.common import DB_URL, RESULTS, ROOT, SECRETS, Ctx, Order, secrets

PY = sys.executable
CRED_FILE = Path(r"C:\Users\KURUGANTI's\setuhaul-aws-credentials.txt")
FACILITIES = ["FAC-JAI-01", "FAC-GGN-01"]
EXTRA_DOCKS = {"FAC-JAI-01": 8, "FAC-GGN-01": 8}


def cli(*args: str) -> str:
    r = subprocess.run([PY, "-m", "setuhaul.cli", *args, "--url", DB_URL], cwd=ROOT, capture_output=True, text=True,
                       env={**__import__("os").environ, "PYTHONPATH": str(ROOT / "src")})
    return (r.stdout + r.stderr)[-400:]


def tweak_db() -> None:
    eng = create_engine(DB_URL)
    assert eng.url.database == "setuhaul_load_test"
    with eng.begin() as c:
        c.execute(text("UPDATE facilities SET close_time = '23:59'"))
        c.execute(text("UPDATE facility_rules SET rule_value = '23:30' WHERE rule_type = 'LAST_NEW_START_TIME'"))
        for fac, n in EXTRA_DOCKS.items():
            short = fac.split("-")[1]
            have = c.execute(text("SELECT count(*) FROM docks WHERE facility_id = :f"), {"f": fac}).scalar_one()
            for i in range(have + 1, have + n + 1):
                c.execute(text("INSERT INTO docks (dock_id, facility_id, dock_code, dock_type, supports_refrigerated, "
                               "max_vehicle_weight_kg, dock_status) VALUES (:i, :f, :c, 'STANDARD', false, 25000, 'ACTIVE') "
                               "ON CONFLICT DO NOTHING"), {"i": f"DOCK-{short}-L{i}", "f": fac, "c": f"L{i}"})
    print(cli("generate-slots", "--facility", "all", "--from", "today", "--days", "3"))


def ensure_users() -> dict:
    """Create the 3 console users (ignored if they exist). Passwords are generated once and kept in .secrets.json."""
    import os
    s = secrets()
    first = not s.get("ops_password")
    if first:
        s = {"ops_password": pysecrets.token_urlsafe(14), "admin_user": "loadadmin", "admin_password": pysecrets.token_urlsafe(14)}
        SECRETS.write_text(json.dumps(s))
        with open(CRED_FILE, "a", encoding="utf-8") as f:
            f.write("\nloadstk loadadmin (OPS_LEAD, load test :8200): " + s["admin_password"] + "\n")
    for user, role, pw in (("loadops1", "OPS", s["ops_password"]), ("loadops2", "OPS", s["ops_password"]),
                           ("loadadmin", "OPS_LEAD", s["admin_password"])):
        subprocess.run([PY, "-m", "setuhaul.cli", "create-user", "--username", user, "--role", role, "--url", DB_URL],
                       cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "SETUHAUL_USER_PASSWORD": pw},
                       capture_output=True, text=True)
    return s


class OpsClient:
    def __init__(self, api: str, user: str, pw: str):
        self.c = httpx.Client(base_url=api + "/api/v1", timeout=60)
        r = self.c.post("/auth/login", json={"username": user, "password": pw})
        r.raise_for_status()
        self.csrf = r.json()["csrf_token"]

    def post(self, path, json_=None):
        return self.c.post(path, json=json_ or {}, headers={"X-CSRF-Token": self.csrf, "Idempotency-Key": uuid.uuid4().hex})

    def get(self, path):
        return self.c.get(path)


def main(argv=None) -> Ctx:
    ap = argparse.ArgumentParser()
    ap.add_argument("--orders", type=int, default=100)
    ap.add_argument("--label", default="A")
    ap.add_argument("--api", default="http://localhost:8201")
    ap.add_argument("--web", default="http://localhost:8200")
    ap.add_argument("--eta-min", type=int, default=25, help="earliest ETA, minutes from now")
    ap.add_argument("--eta-span", type=int, default=75, help="ETAs spread over this many minutes")
    a = ap.parse_args(argv)
    tweak_db()
    s = ensure_users()
    admin = OpsClient(a.api, s["admin_user"], s["admin_password"])
    run_id = f"{a.label}-{datetime.now().strftime('%m%d-%H%M%S')}"
    tag = run_id.replace("-", "")[:10]
    rng = random.Random(42)
    now = datetime.now(timezone.utc)
    n = a.orders
    drivers = [{"driver_id": f"LD{tag}{i:03d}", "carrier_id": f"CAR00{1 + i % 4}", "driver_name": f"Load Driver {i}",
                "phone": f"+919{int(datetime.now().timestamp()) % 100000:05d}{i:03d}", "licence_number": f"LT{tag}{i:03d}", "home_base_city": "Delhi"}
               for i in range(n)]
    vehicles = [{"vehicle_id": f"LV{tag}{i:03d}", "carrier_id": drivers[i]["carrier_id"], "vehicle_type_code": "32FT_SXL",
                 "registration_number": f"LT{tag[-6:]}{i:03d}", "capacity_kg": 15000} for i in range(n)]
    orders, assigns, ships = [], [], []
    for i in range(n):
        sid = f"LT{tag}{i:03d}"
        eta = now + timedelta(minutes=a.eta_min + rng.random() * a.eta_span)
        fac = FACILITIES[0] if i % 5 < 3 else FACILITIES[1]
        orders.append({"shipment_id": sid, "order_reference": f"ORD-{tag}-{i:03d}", "origin_name": f"Load Origin {i % 7}",
                       "origin_city": "Delhi", "destination_facility_id": fac, "customer_name": f"Load Customer {i:03d}",
                       "product_category": "FMCG", "load_weight_kg": rng.choice([6000, 9000, 12000]),
                       "pallet_count": 20, "required_dock_type": "STANDARD", "temperature_control_required": False,
                       "priority_code": rng.choices(["NORMAL", "HIGH", None], [75, 20, 5])[0],
                       "planned_departure_ts": (now - timedelta(hours=3)).isoformat(), "original_eta_ts": eta.isoformat(),
                       "expected_unload_min": rng.choice([30, 30, 45])})
        assigns.append({"shipment_id": sid, "carrier_id": drivers[i]["carrier_id"], "driver_id": drivers[i]["driver_id"],
                        "vehicle_id": vehicles[i]["vehicle_id"], "departed_at": (now - timedelta(hours=2, minutes=rng.randrange(30))).isoformat(),
                        "reported_order_reference": f"ORD-{tag}-{i:03d}"})
        ships.append((sid, fac, drivers[i]["driver_id"], vehicles[i]["registration_number"], f"ORD-{tag}-{i:03d}"))
    r = admin.post("/ops/imports/planning", {"orders": orders}); r.raise_for_status(); print("planning", r.json())
    r = admin.post("/ops/imports/carrier", {"assignments": assigns, "drivers": drivers, "vehicles": vehicles}); r.raise_for_status()
    print("carrier", {k: v for k, v in r.json().items() if k != "shipment_ids"})
    out: list[Order] = []
    bad = 0
    for sid, fac, drv, truck, ref in ships:
        t = admin.post(f"/ops/shipments/{sid}/tracking-id")
        h = admin.post(f"/ops/shipments/{sid}/handover-code")
        if t.status_code != 200 or h.status_code != 200:
            bad += 1
            print("issue failed", sid, t.status_code, h.status_code, t.text[:100], h.text[:100])
            continue
        out.append(Order(ref, sid, t.json()["tracking_id"], h.json()["detail"]["code"], truck, fac, drv))
    print(f"seeded {len(out)} orders ({bad} not usable)")
    ctx = Ctx(web_url=a.web, api_url=a.api, run_id=run_id, run_label=a.label, orders=out,
              ops_users=[("loadops1", s["ops_password"]), ("loadops2", s["ops_password"])],
              out_dir=RESULTS / run_id)
    ctx.out_dir.mkdir(parents=True, exist_ok=True)
    ctx.save(RESULTS / f"ctx-{a.label}.json")
    return ctx


if __name__ == "__main__":
    main()
