from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from setuhaul.db import is_unique_violation

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 8, 4, 9, 0, tzinfo=IST)

UNIQUE, FK, CHECK, EXCL, INTEGRITY = "23505", "23503", "23514", "23P01", "23000"


def expect(conn, fn, sqlstate, constraint=None, message=None):
    """Run fn in a savepoint; assert it fails with exactly this SQLSTATE (and constraint / message)."""
    with pytest.raises(DBAPIError) as info:
        with conn.begin_nested():
            fn()
    orig = info.value.orig
    assert orig.sqlstate == sqlstate, f"{orig.sqlstate}: {orig}"
    if constraint is not None:
        assert orig.diag.constraint_name == constraint, f"{orig.diag.constraint_name}: {orig}"
    if message is not None:
        assert message in str(orig)
    return info.value


def _free_slots(conn, n=2):
    rows = conn.execute(text(
        """
        SELECT s.slot_id, s.facility_id, s.slot_start_ts, s.slot_end_ts FROM appointment_slots s
        WHERE s.slot_status = 'OPEN'
          AND NOT EXISTS (SELECT 1 FROM capacity_claims c WHERE c.slot_id = s.slot_id
                          AND c.status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS'))
          AND NOT EXISTS (SELECT 1 FROM appointments a WHERE a.slot_id = s.slot_id)
        ORDER BY s.slot_id LIMIT :n
        """
    ), {"n": n}).mappings().all()
    assert len(rows) == n
    return rows


def _free_shipments(conn, n=2):
    rows = conn.execute(text(
        """
        SELECT shipment_id FROM shipments sh
        WHERE NOT EXISTS (SELECT 1 FROM capacity_claims c WHERE c.shipment_id = sh.shipment_id
                          AND c.status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS'))
        ORDER BY shipment_id LIMIT :n
        """
    ), {"n": n}).scalars().all()
    assert len(rows) == n
    return rows


def _claim(conn, shipment_id, slot, status="HELD", expires=True, key=None, facility=None,
          window_start=None, window_end=None, appointment_id=None):
    conn.execute(text(
        """
        INSERT INTO capacity_claims (shipment_id, slot_id, facility_id, window_start, window_end, status,
                                     expires_at, idempotency_key, appointment_id, created_by_type,
                                     created_at, updated_at)
        VALUES (:sh, :slot, :fac, :ws, :we, :status, :exp, :key, :appt, 'OPS', :now, :now)
        """
    ), {"sh": shipment_id, "slot": slot["slot_id"], "fac": facility or slot["facility_id"],
        "ws": window_start or slot["slot_start_ts"], "we": window_end or slot["slot_end_ts"],
        "status": status, "exp": NOW + timedelta(minutes=10) if expires else None,
        "key": key, "appt": appointment_id, "now": NOW})


def test_second_active_claim_on_slot_rejected(conn):
    slot = _free_slots(conn, 1)[0]
    s1, s2 = _free_shipments(conn, 2)
    _claim(conn, s1, slot)
    err = expect(conn, lambda: _claim(conn, s2, slot), UNIQUE, "ux_active_claim_per_slot")
    assert is_unique_violation(err, "ux_active_claim_per_slot")
    assert not is_unique_violation(err, "some_other_index")
    for status in ("REQUESTED", "CONFIRMED", "IN_PROGRESS"):
        expect(conn, lambda status=status: _claim(conn, s2, slot, status=status, expires=False),
               UNIQUE, "ux_active_claim_per_slot")


def test_new_hold_accepted_after_release_or_expiry(conn):
    slot = _free_slots(conn, 1)[0]
    s1, s2 = _free_shipments(conn, 2)
    for ended in ("EXPIRED", "RELEASED"):
        _claim(conn, s1, slot, status=ended, expires=False)
    _claim(conn, s2, slot, status="HELD")
    assert conn.execute(text("SELECT count(*) FROM capacity_claims WHERE slot_id = :s"),
                        {"s": slot["slot_id"]}).scalar_one() == 3


def test_held_requires_expires_at(conn):
    slot = _free_slots(conn, 1)[0]
    s1 = _free_shipments(conn, 1)[0]
    expect(conn, lambda: _claim(conn, s1, slot, status="HELD", expires=False), CHECK,
           "ck_claim_held_needs_expiry")


def test_second_held_or_requested_for_same_shipment_rejected(conn):
    slot_a, slot_b = _free_slots(conn, 2)
    s1 = _free_shipments(conn, 1)[0]
    _claim(conn, s1, slot_a, status="HELD")
    expect(conn, lambda: _claim(conn, s1, slot_b, status="HELD"), UNIQUE, "ux_pending_claim_per_shipment")
    expect(conn, lambda: _claim(conn, s1, slot_b, status="REQUESTED", expires=False), UNIQUE,
           "ux_pending_claim_per_shipment")


def test_rebook_swap_allows_confirmed_plus_held_but_not_two_confirmed(conn):
    slot_a, slot_b, slot_c = _free_slots(conn, 3)
    s1 = _free_shipments(conn, 1)[0]
    _claim(conn, s1, slot_a, status="CONFIRMED", expires=False)
    _claim(conn, s1, slot_b, status="HELD")  # swap: new hold while the old one stays CONFIRMED
    expect(conn, lambda: _claim(conn, s1, slot_c, status="CONFIRMED", expires=False), UNIQUE,
           "ux_booked_claim_per_shipment")
    expect(conn, lambda: _claim(conn, s1, slot_c, status="IN_PROGRESS", expires=False), UNIQUE,
           "ux_booked_claim_per_shipment")


def test_idempotency_key_unique(conn):
    slot_a, slot_b = _free_slots(conn, 2)
    s1, s2 = _free_shipments(conn, 2)
    _claim(conn, s1, slot_a, key="k1")
    expect(conn, lambda: _claim(conn, s2, slot_b, key="k1"), UNIQUE, "capacity_claims_idempotency_key_key")


def test_claim_facility_must_match_slot(conn):
    slot = _free_slots(conn, 1)[0]
    s1 = _free_shipments(conn, 1)[0]
    other = "FAC-JAI-01" if slot["facility_id"] != "FAC-JAI-01" else "FAC-GGN-01"
    expect(conn, lambda: _claim(conn, s1, slot, facility=other), FK, "fk_claim_slot_window")


def test_claim_window_must_match_slot(conn):
    slot = _free_slots(conn, 1)[0]
    s1 = _free_shipments(conn, 1)[0]
    expect(conn, lambda: _claim(conn, s1, slot, window_start=datetime(2020, 1, 1, tzinfo=IST),
                                window_end=datetime(2020, 1, 1, 1, tzinfo=IST)), FK, "fk_claim_slot_window")
    expect(conn, lambda: _claim(conn, s1, slot, window_end=slot["slot_end_ts"] + timedelta(hours=1)),
           FK, "fk_claim_slot_window")


def _unclaimed_appointment(conn):
    return conn.execute(text(
        "SELECT appointment_id, slot_id FROM appointments a WHERE NOT EXISTS "
        "(SELECT 1 FROM capacity_claims c WHERE c.appointment_id = a.appointment_id) "
        "ORDER BY appointment_id LIMIT 1"
    )).mappings().one()


def test_claim_appointment_must_be_on_same_slot(conn):
    appt = _unclaimed_appointment(conn)
    other_slot = next(s for s in _free_slots(conn, 2) if s["slot_id"] != appt["slot_id"])
    s1 = _free_shipments(conn, 1)[0]
    expect(conn, lambda: _claim(conn, s1, other_slot, appointment_id=appt["appointment_id"]), FK,
           "fk_claim_appointment_slot")


def test_one_claim_per_appointment(conn):
    appt = _unclaimed_appointment(conn)
    slot = conn.execute(text(
        "SELECT slot_id, facility_id, slot_start_ts, slot_end_ts FROM appointment_slots WHERE slot_id = :s"
    ), {"s": appt["slot_id"]}).mappings().one()
    s1 = _free_shipments(conn, 1)[0]
    _claim(conn, s1, slot, status="EXPIRED", expires=False, appointment_id=appt["appointment_id"])
    expect(conn, lambda: _claim(conn, s1, slot, status="RELEASED", expires=False,
                                appointment_id=appt["appointment_id"]), UNIQUE, "ux_claim_per_appointment")
    # several claims without an appointment are fine
    _claim(conn, s1, slot, status="EXPIRED", expires=False)
    _claim(conn, s1, slot, status="RELEASED", expires=False)


def test_supplied_appointment_partial_indexes_enforced(conn):
    active = conn.execute(text(
        "SELECT * FROM appointments WHERE appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS') "
        "AND is_current ORDER BY appointment_id LIMIT 1"
    )).mappings().one()
    other_shipment = conn.execute(text(
        "SELECT shipment_id FROM shipments WHERE shipment_id <> :s ORDER BY shipment_id LIMIT 1"
    ), {"s": active["shipment_id"]}).scalar_one()
    free_slot = _free_slots(conn, 1)[0]

    def insert(appt_id, shipment, slot):
        conn.execute(text(
            """
            INSERT INTO appointments (appointment_id, shipment_id, slot_id, appointment_status, booking_source,
                                      is_current, booked_at, updated_at)
            VALUES (:id, :sh, :slot, 'CONFIRMED', 'PLANNER', true, :now, :now)
            """
        ), {"id": appt_id, "sh": shipment, "slot": slot, "now": NOW})

    expect(conn, lambda: insert("APT-X1", other_shipment, active["slot_id"]), UNIQUE,
           "ux_active_appointment_per_slot")
    expect(conn, lambda: insert("APT-X2", active["shipment_id"], free_slot["slot_id"]), UNIQUE,
           "ux_current_active_appointment_per_shipment")


def test_usage_events_and_audit_log_append_only(conn):
    audit_before = conn.execute(text("SELECT count(*) FROM audit_log")).scalar_one()  # B2: seed checks write audit rows
    conn.execute(text(
        "INSERT INTO usage_events (occurred_at, component, unit, quantity) VALUES (:t, 'x', 'API_CALL', 1)"
    ), {"t": NOW})
    conn.execute(text(
        "INSERT INTO audit_log (occurred_at, actor_type, action, entity_type, entity_id) "
        "VALUES (:t, 'SYSTEM', 'a', 'e', '1')"
    ), {"t": NOW})
    for table, update in (("usage_events", "SET quantity = 2"), ("audit_log", "SET action = 'b'")):
        expect(conn, lambda t=table, u=update: conn.execute(text(f"UPDATE {t} {u}")), INTEGRITY,
               message=f"UPDATE on {table} is not allowed: table is append-only")
        expect(conn, lambda t=table: conn.execute(text(f"DELETE FROM {t}")), INTEGRITY,
               message=f"DELETE on {table} is not allowed: table is append-only")
        expect(conn, lambda t=table: conn.execute(text(f"TRUNCATE {t}")), INTEGRITY,
               message=f"TRUNCATE on {table} is not allowed: table is append-only")
    assert conn.execute(text("SELECT count(*) FROM usage_events")).scalar_one() == 1
    assert conn.execute(text("SELECT count(*) FROM audit_log")).scalar_one() == audit_before + 1


def _facility_event(conn, late, reason):
    conn.execute(text(
        """
        INSERT INTO facility_events (facility_id, event_type, event_ts, recorded_at, source, recorded_by,
                                     is_late_entry, late_reason)
        VALUES ('FAC-GGN-01', 'GATE_IN', :t, :t, 'FACILITY_STAFF', 'gate-1', :late, :reason)
        """
    ), {"t": NOW, "late": late, "reason": reason})


def test_late_facility_event_needs_reason(conn):
    expect(conn, lambda: _facility_event(conn, True, None), CHECK, "ck_facility_event_late_reason")
    _facility_event(conn, True, "gate terminal was down")
    _facility_event(conn, False, None)


def _price(conn, start, end, unit="LLM_INPUT_TOKENS", model="m1"):
    conn.execute(text(
        """
        INSERT INTO price_book (unit, provider, model, unit_price, per_quantity, currency, effective_from, effective_to)
        VALUES (:unit, 'p', :model, 1, 1000, 'USD', :f, :t)
        """
    ), {"unit": unit, "model": model, "f": start, "t": end})


def test_price_book_overlap_rejected(conn):
    d1 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    d2 = datetime(2026, 6, 1, tzinfo=timezone.utc)
    d3 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    _price(conn, d1, d2)
    expect(conn, lambda: _price(conn, d1 + timedelta(days=10), d3), EXCL, "price_book_no_overlap")
    expect(conn, lambda: _price(conn, d2 - timedelta(days=1), None), EXCL, "price_book_no_overlap")
    _price(conn, d2, None)                       # adjacent range is fine
    _price(conn, d1, d2, model="other-model")    # different key is fine
