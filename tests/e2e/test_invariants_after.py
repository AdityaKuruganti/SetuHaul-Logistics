"""B12a: `system_invariants` itself bites (each audit finds a planted violation) and the CLI exits 0 on a clean DB."""
from __future__ import annotations

import contextlib
import json

import pytest
from sqlalchemy import text

from setuhaul.hardening import format_violations, system_invariants
from tests.capacity_fixtures import NOW
from tests.e2e import harness as H

pytestmark = pytest.mark.e2e


def codes(env, c=None, **kw):
    if c is not None:
        return {v.code for v in system_invariants(c, env.settings, **kw)}
    with env.engine.connect() as conn:
        return {v.code for v in system_invariants(conn, env.settings, **kw)}


@contextlib.contextmanager
def planted(env):
    """A connection whose writes are rolled back: planted violations never reach the shared scratch DB."""
    conn = env.engine.connect()
    trans = conn.begin()
    try:
        yield conn
    finally:
        trans.rollback()
        conn.close()


def test_clean_world_has_no_violations(env, make_world):
    H.build_world(env, make_world, {"shipments": [{"alias": "a"}]})
    assert codes(env) == set()
    with env.engine.connect() as c:
        assert format_violations(system_invariants(c)).startswith("OK")


def test_escalation_without_handoff_is_found(env, make_world):
    H.build_world(env, make_world, {"shipments": [{"alias": "a"}]})
    with planted(env) as c:
        c.execute(text("INSERT INTO escalations (shipment_id, trigger_code, handoff, status, opened_at, dedupe_key) "
                       "VALUES (:s, 'E4', '{}'::jsonb, 'OPEN', :n, :k)"),
                  {"s": env.ships["a"], "n": NOW, "k": f"e2e-nohand-{env.ships['a']}"})
        assert "escalation_without_handoff_record" in codes(env, c)


def test_priority_defaulted_booking_moved_and_second_move_same_day_are_found(env, make_world):
    H.build_world(env, make_world, {"shipments": [{"alias": "a", "priority_defaulted": True}]})
    with planted(env) as c:
        for _ in range(2):
            c.execute(text("INSERT INTO audit_log (occurred_at, actor_type, actor_ref, action, entity_type, entity_id, shipment_id) "
                           "VALUES (:n, 'OPS', 'ops-1', 'PRIORITY_RESCHEDULE', 'capacity_claim', 'x', :s)"),
                      {"n": NOW, "s": env.ships["a"]})
        assert {"priority_defaulted_booking_moved", "priority_moves_per_day_exceeded"} <= codes(env, c)


def test_delivered_internal_event_and_non_terminal_outbox_after_relay_are_found(env, make_world):
    H.build_world(env, make_world, {"shipments": [{"alias": "a"}]})
    with planted(env) as c:
        for k, status in (("e2e-int-1", "DELIVERED"), ("e2e-int-2", "PENDING")):
            c.execute(text("INSERT INTO outbox (event_type, aggregate_type, aggregate_id, shipment_id, payload, created_at, "
                           "available_at, status, dedupe_key) VALUES ('BOOKING_RELEASED_FOR_MOVE', 'capacity_claim', 'x', :s, "
                           "CAST(:p AS jsonb), :n, :n, :st, :k)"),
                      {"s": env.ships["a"], "p": json.dumps({}), "n": NOW, "st": status, "k": k})
        assert "internal_event_fanned_out" in codes(env, c)
        c.execute(text("DELETE FROM outbox WHERE dedupe_key = 'e2e-int-1'"))  # only the PENDING internal row is left
        assert "internal_event_fanned_out" in codes(env, c)  # B11: any outbox row of an internal type is a violation
        assert "outbox_row_not_terminal_after_relay" in codes(env, c, relay_ran=True)
        assert "outbox_row_not_terminal_after_relay" not in codes(env, c)


def test_cli_check_invariants_exit_code(e2e_engine):
    from setuhaul.cli import main
    assert main(["check-invariants", "--url", e2e_engine.url.render_as_string(hide_password=False)]) == 0
