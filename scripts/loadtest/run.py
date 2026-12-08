r"""One command runs the whole load test (seed -> actors in parallel -> drain -> integrity -> report).

  .venv\Scripts\python -m scripts.loadtest.run --label A --llm loadfake --orders 100 --drivers 100 --customers 100 --ops 2
  .venv\Scripts\python -m scripts.loadtest.run --label B --llm openrouter        (real free model)

The load stack (docker-compose.load.yml, project loadstk, :8200 web / :8201 api) is (re)started with the chosen LLM
provider unless --no-restart. It uses DB setuhaul_load_test only."""
from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from sqlalchemy import create_engine, text

from scripts.loadtest import checks, customers, drivers, monitor, ops, report, setup
from scripts.loadtest.common import RESULTS, ROOT, Ctx, Recorder

DOCKER_BIN = r"C:\Users\KURUGANTI's\AppData\Local\Programs\DockerDesktop\resources\bin"


def reset_db() -> None:
    """Fresh load DB (drop + migrate + seed) so leftover unbooked orders from earlier runs do not distort the queue.
    Only ever the _load_test database. The app containers are stopped first so no connection holds it."""
    env = {**os.environ, "COMPOSE_PROJECT_NAME": "loadstk", "PATH": os.environ.get("PATH", "") + os.pathsep + DOCKER_BIN}
    subprocess.run(["docker", "compose", "-f", "docker-compose.load.yml", "stop", "api", "sweeper"], cwd=ROOT, env=env,
                   capture_output=True)
    url = setup.DB_URL
    assert url.endswith("/setuhaul_load_test")
    r = subprocess.run([sys.executable, "-m", "setuhaul.cli", "reset-db", "--yes", "--url", url], cwd=ROOT,
                       env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, capture_output=True, text=True)
    print("reset-db:", (r.stdout + r.stderr)[-200:].strip())


def restart_stack(llm: str, workers: int = 2) -> None:
    env = {**os.environ, "COMPOSE_PROJECT_NAME": "loadstk", "LLM_PROVIDER": llm, "WEB_WORKERS": str(workers),
           "SETUHAUL_LOADFAKE_ENABLED": "1" if llm == "loadfake" else "",
           "PATH": os.environ.get("PATH", "") + os.pathsep + DOCKER_BIN}
    subprocess.run(["docker", "compose", "-f", "docker-compose.load.yml", "up", "-d", "--force-recreate", "api", "sweeper"],
                   cwd=ROOT, env=env, check=True, capture_output=True)
    subprocess.run(["docker", "compose", "-f", "docker-compose.load.yml", "up", "-d", "web", "driver-chat"],
                   cwd=ROOT, env=env, check=True, capture_output=True)
    for _ in range(60):
        try:
            if httpx.get("http://localhost:8201/healthz", timeout=3).status_code == 200 and \
               httpx.get("http://localhost:8200/app/healthz", timeout=3).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(2)
    raise SystemExit("load stack did not become healthy")


def open_work(db_url: str, ids: list[str]) -> tuple[int, int]:
    """(shipments with a hold/request still pending, shipments with a confirmed booking not yet gated out)."""
    eng = create_engine(db_url)
    try:
        with eng.connect() as c:
            pend = c.execute(text("SELECT count(DISTINCT shipment_id) FROM capacity_claims WHERE shipment_id = ANY(:i) "
                                  "AND status IN ('HELD','REQUESTED')"), {"i": ids}).scalar_one()
            conf = c.execute(text(
                "SELECT count(DISTINCT cc.shipment_id) FROM capacity_claims cc WHERE cc.shipment_id = ANY(:i) "
                "AND cc.status IN ('CONFIRMED','IN_PROGRESS') AND NOT EXISTS (SELECT 1 FROM facility_events e "
                "WHERE e.shipment_id = cc.shipment_id AND e.event_type = 'GATE_OUT' AND e.undone_at IS NULL)"),
                {"i": ids}).scalar_one()
        return pend, conf
    finally:
        eng.dispose()


async def main_async(a, ctx: Ctx) -> None:
    ctx.started_at = datetime.now(timezone.utc)
    rec = Recorder(ctx.out_dir)
    rec.event("run_start", label=ctx.run_label, orders=len(ctx.orders), drivers=a.drivers, customers=a.customers,
              ops=a.ops, llm=a.llm)
    stop_bg, stop_ops = asyncio.Event(), asyncio.Event()
    drv_ctx = Ctx(**{**ctx.__dict__, "orders": ctx.orders[:a.drivers]})
    ctx.ops_users = ctx.ops_users[:a.ops]
    bg = [asyncio.create_task(monitor.run(ctx, rec, stop_bg)),
          asyncio.create_task(customers.run(ctx, rec, stop_bg, limit=a.customers)),
          asyncio.create_task(ops.run(ctx, rec, stop_ops))]
    t0 = time.time()
    if a.ops_only:
        rec.event("ops_only_phase")
    else:
      try:
        await asyncio.wait_for(drivers.run(drv_ctx, rec, asyncio.Event(), ramp_s=a.ramp, timeout=a.turn_timeout),
                               timeout=a.driver_deadline)
      except asyncio.TimeoutError:
        rec.event("driver_deadline_hit", seconds=a.driver_deadline)
    rec.event("drain_start")
    ids = [o.shipment_id for o in ctx.orders]
    while time.time() - t0 < a.max_seconds:
        pend, conf = await asyncio.to_thread(open_work, ctx.db_url, ids)
        rec.event("drain_poll", pending=pend, confirmed_open=conf)
        if pend == 0 and conf == 0:
            break
        await asyncio.sleep(15)
    rec.event("drain_end", seconds=round(time.time() - t0))
    await asyncio.sleep(20)  # a last portal poll sees the final state
    stop_ops.set(); stop_bg.set()
    await asyncio.gather(*bg, return_exceptions=True)
    rec.event("run_end")
    rec.close()


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="A")
    ap.add_argument("--llm", default="loadfake", choices=["loadfake", "openrouter"])
    ap.add_argument("--orders", type=int, default=100)
    ap.add_argument("--drivers", type=int, default=100)
    ap.add_argument("--customers", type=int, default=100)
    ap.add_argument("--ops", type=int, default=2)
    ap.add_argument("--ramp", type=float, default=60, help="drivers start within this many seconds")
    ap.add_argument("--turn-timeout", type=float, default=240)
    ap.add_argument("--driver-deadline", type=float, default=1500, help="stop the driver actors after this many seconds")
    ap.add_argument("--max-seconds", type=float, default=2400, help="cap on run + drain")
    ap.add_argument("--eta-min", type=int, default=25)
    ap.add_argument("--eta-span", type=int, default=75)
    ap.add_argument("--no-restart", action="store_true")
    ap.add_argument("--ops-only", action="store_true", help="no drivers: ops users work the orders already requested (use with --ctx --keep-db --no-restart)")
    ap.add_argument("--keep-db", action="store_true", help="do not reset the load DB first")
    ap.add_argument("--workers", type=int, default=2, help="uvicorn workers of the load api (default 2 = as shipped)")
    ap.add_argument("--ctx", help="reuse a saved ctx instead of seeding")
    a = ap.parse_args(argv)
    if not a.keep_db and not a.ctx:
        reset_db()
    if not a.no_restart:
        restart_stack(a.llm, a.workers)
    ctx = Ctx.load(a.ctx) if a.ctx else setup.main(["--orders", str(a.orders), "--label", a.label,
                                                    "--eta-min", str(a.eta_min), "--eta-span", str(a.eta_span)])
    if a.ctx:  # a reused ctx gets a fresh run directory
        ctx.run_id = f"{a.label}-{datetime.now().strftime('%m%d-%H%M%S')}"
        ctx.run_label = a.label
        ctx.out_dir = RESULTS / ctx.run_id
        ctx.out_dir.mkdir(parents=True, exist_ok=True)
    asyncio.run(main_async(a, ctx))
    res = checks.integrity(ctx)
    print("integrity:", res["overall"])
    ctx.save(ctx.out_dir / "ctx.json")
    print("report:", report.build(RESULTS))


if __name__ == "__main__":
    main()
