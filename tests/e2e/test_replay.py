"""B12a: data-driven scenario replay. Each scenario file drives driver turns (B9 graph via the `driver_turn` seam),
ops actions (B4-B7 services) and sweeper ticks, then audits the whole system."""
from __future__ import annotations

import pytest

from tests.e2e import harness as H

pytestmark = pytest.mark.e2e

SCENARIO_NAMES = ["ops_only_mvp", "delay_hold_request_confirm", "two_drivers_last_slot", "breakdown_cancel_swap_yes",
                  "critical_no_window_e4"]


@pytest.mark.parametrize("name", SCENARIO_NAMES)
def test_scenario_replay(name, env, make_world):
    spec = H.load_scenario(name)
    H.build_world(env, make_world, spec)
    H.run_steps(env, spec)
    H.check_end_state(env, spec)
    sids = list(env.ships.values())
    H.audit_after(env, sids)
    cost = H.trace_and_cost_complete(env, sids)
    assert set(cost) == {s for s in sids if env.replied.get(s)}  # every replayed order has a cost summary


def test_ops_only_flow_needs_no_chat_and_leaves_an_audit_trail_per_order(env, make_world):
    spec = H.load_scenario("ops_only_mvp")
    H.build_world(env, make_world, spec)
    H.run_steps(env, spec)
    assert env.replied == {}  # the MVP flow needs no driver chat at all
    for sid in env.ships.values():
        assert env.one("SELECT count(*) FROM audit_log WHERE shipment_id = :s", s=sid) > 0, sid


def test_seeded_in_flight_trucks_driver_reports_never_move_a_stage(env):
    """SHP1002 (at a dock) and SHP1003-1005 (in the yard): a driver status turn leaves the official record untouched."""
    sids = ["SHP1002", "SHP1003", "SHP1004", "SHP1005"]
    env.clock.set(__import__("tests.conftest", fromlist=["SEED_CLOCK_START"]).SEED_CLOCK_START)
    before = {s: (env.one("SELECT current_status FROM shipments WHERE shipment_id = :s", s=s),
                  env.one("SELECT count(*) FROM facility_events WHERE shipment_id = :s", s=s)) for s in sids}
    for s in sids:
        res = H.say_as(env, s, "where is my booking?", "status")
        assert res.outcome in ("REPLIED", "NEEDS_CLARIFICATION", "ESCALATED"), (s, res.outcome, res.reply)
    after = {s: (env.one("SELECT current_status FROM shipments WHERE shipment_id = :s", s=s),
                 env.one("SELECT count(*) FROM facility_events WHERE shipment_id = :s", s=s)) for s in sids}
    assert after == before
    H.audit_after(env, sids, check_ops_confirmed=False)  # seeded bookings predate the audit log
