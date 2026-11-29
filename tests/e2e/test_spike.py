"""B12a spike: ~30 driver messages from 10 drivers in 30 simulated minutes, >= 5 competing for the same last run, turns
in parallel threads (real concurrency) interleaved with sweeper ticks and ops confirms. Fake LLM, real PostgreSQL.

Seeded RNG: the seed is in every failure message; re-run with E2E_SEED=<n>. Size and workers are test parameters."""
from __future__ import annotations

import os
import random
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from tests.capacity_fixtures import ist
from tests.e2e import harness as H

pytestmark = pytest.mark.e2e

SEED = int(os.environ.get("E2E_SEED", "20261127"))
DRIVERS = int(os.environ.get("E2E_DRIVERS", "10"))   # x 3 messages = 30
WORKERS = int(os.environ.get("E2E_WORKERS", "8"))
SPAN_MIN = 30                                          # simulated minutes; message rounds at 0, 4, 8 (< hold TTL)
ROUNDS = ((0, "I will be late, I need a new slot", "book"), (4, "yes, send it to ops", "send"),
          (8, "where is my booking?", "status"))


def test_spike_parallel_drivers_one_last_run(env, make_world):
    rng = random.Random(SEED)
    ctx = f"seed={SEED} (re-run with E2E_SEED={SEED})"
    spec = {"world": {"docks": 3, "hours": [8, 12], "leave_free": {8: 1}},
            "shipments": [{"alias": f"d{i}", "eta_hour": 7.0 + rng.choice([0, 0.25, 0.5])} for i in range(DRIVERS)]}
    H.build_world(env, make_world, spec)
    sids = list(env.ships.values())
    base = ist(6, 0)
    env.clock.set(base)
    first_hold: dict[str, str] = {}
    errors: list[BaseException] = []
    lock = threading.Lock()

    def ops_and_sweeper():  # runs beside the drivers: sweeper ticks and ops confirms
        for _ in range(3):
            try:
                H.sweep(env)
                H.ops_confirm_all_requested(env)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

    def drive(sid, text_in, policy):
        try:
            res = H.say_as(env, sid, text_in, policy)
            if policy == "book":
                holds = [t["outcome"] for t in res.tool_log if t["tool"] == "hold_window"]
                with lock:
                    first_hold[sid] = holds[0] if holds else "NONE"
            return res
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    sent = 0
    for minute, text_in, policy in ROUNDS:
        env.clock.set(base + timedelta(minutes=minute))
        order = list(sids)
        rng.shuffle(order)
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            jobs = [pool.submit(drive, s, text_in, policy) for s in order]
            if minute:
                jobs.append(pool.submit(ops_and_sweeper))
            for j in jobs:
                j.result()
        sent += len(order)
    for minute in range(12, SPAN_MIN + 1, 6):  # drain: more ticks and ops confirms until the 30th minute
        env.clock.set(base + timedelta(minutes=minute))
        H.sweep(env)
        H.ops_confirm_all_requested(env)

    assert not errors, (ctx, [repr(e) for e in errors[:3]])
    assert sent == DRIVERS * 3
    # >= 5 drivers competed for the one free run at 08:00; at most one claim ever holds that slot
    assert len(first_hold) >= 5, ctx
    assert any(o == "HELD" for o in first_hold.values()), (ctx, first_hold)
    last = env.world.slot(0, 8)
    assert env.one("SELECT count(*) FROM capacity_claims WHERE slot_id = :s AND status IN "
                   "('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')", s=last) <= 1, ctx
    H.audit_after(env, sids)  # 0 double bookings / policy violations / hand-off-less escalations; ops-only confirmations
    H.trace_and_cost_complete(env, sids)
