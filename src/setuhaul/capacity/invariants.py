"""Double-booking invariant queries. Each query must return ZERO rows at all times.

Used by the test suite after every test and by the integrity gate; B12 can run it as a health check.
The database already enforces most of these with unique indexes; this module is the independent check that
nothing (a future migration, a direct write, a bug in a mapping) has weakened them.
"""
from __future__ import annotations

from sqlalchemy import Connection, text

INVARIANTS: dict[str, str] = {
    # 1. never two active claims on one slot
    "slot_with_multiple_active_claims": """
        SELECT slot_id, count(*) AS n FROM capacity_claims
        WHERE status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')
        GROUP BY slot_id HAVING count(*) > 1""",
    # 2a. at most one pending (HELD / REQUESTED) claim per shipment
    "shipment_with_multiple_pending_claims": """
        SELECT shipment_id, count(*) AS n FROM capacity_claims
        WHERE status IN ('HELD','REQUESTED') AND run_index = 0   -- one booking = one primary row
        GROUP BY shipment_id HAVING count(*) > 1""",
    # 2b. at most one booked (CONFIRMED / IN_PROGRESS) claim per shipment
    "shipment_with_multiple_booked_claims": """
        SELECT shipment_id, count(*) AS n FROM capacity_claims
        WHERE status IN ('CONFIRMED','IN_PROGRESS') AND run_index = 0
        GROUP BY shipment_id HAVING count(*) > 1""",
    # 3. an active appointment must have a matching active claim on the same slot
    "active_appointment_without_matching_claim": """
        SELECT a.appointment_id, a.slot_id, a.appointment_status FROM appointments a
        WHERE a.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
          AND NOT EXISTS (
            SELECT 1 FROM capacity_claims c
            WHERE c.appointment_id = a.appointment_id AND c.slot_id = a.slot_id
              AND c.shipment_id = a.shipment_id
              AND ((c.status = 'REQUESTED' AND a.appointment_status = 'PENDING_CONFIRMATION')
                OR (c.status = 'CONFIRMED' AND a.appointment_status = 'CONFIRMED')
                OR (c.status = 'IN_PROGRESS' AND a.appointment_status = 'IN_PROGRESS')))""",
    # 3b. and the other way round: a REQUESTED / CONFIRMED / IN_PROGRESS claim must have its appointment
    "booking_claim_without_matching_appointment": """
        SELECT c.claim_id::text AS claim_id, c.slot_id, c.status FROM capacity_claims c
        WHERE c.status IN ('REQUESTED','CONFIRMED','IN_PROGRESS') AND c.run_index = 0
          AND NOT EXISTS (
            SELECT 1 FROM appointments a
            WHERE a.appointment_id = c.appointment_id AND a.slot_id = c.slot_id
              AND ((c.status = 'REQUESTED' AND a.appointment_status = 'PENDING_CONFIRMATION')
                OR (c.status = 'CONFIRMED' AND a.appointment_status = 'CONFIRMED')
                OR (c.status = 'IN_PROGRESS' AND a.appointment_status = 'IN_PROGRESS')))""",
    # 4. at most one current active appointment per shipment
    "shipment_with_multiple_current_appointments": """
        SELECT shipment_id, count(*) AS n FROM appointments
        WHERE is_current AND appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
        GROUP BY shipment_id HAVING count(*) > 1""",
    # 5. never two active appointments on one slot
    "slot_with_multiple_active_appointments": """
        SELECT slot_id, count(*) AS n FROM appointments
        WHERE appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
        GROUP BY slot_id HAVING count(*) > 1""",
    # 7. runs (B4.1): every row of a booking shares shipment, status, facility and dock
    "booking_rows_disagree": """
        SELECT c.booking_ref::text AS booking_ref FROM capacity_claims c JOIN appointment_slots s USING (slot_id)
        GROUP BY c.booking_ref
        HAVING count(DISTINCT c.shipment_id) > 1 OR count(DISTINCT c.status) > 1
            OR count(DISTINCT c.facility_id) > 1 OR count(DISTINCT s.dock_id) > 1""",
    # 8. run_index is exactly 0..k-1, k = run_length on every row, and the primary row's id is the booking_ref
    "booking_run_index_broken": """
        SELECT booking_ref::text AS booking_ref FROM capacity_claims
        GROUP BY booking_ref
        HAVING min(run_index) <> 0 OR max(run_index) <> count(*) - 1 OR count(DISTINCT run_index) <> count(*)
            OR count(DISTINCT run_length) > 1 OR max(run_length) <> count(*)
            OR count(*) FILTER (WHERE run_index = 0 AND claim_id = booking_ref) <> 1""",
    # 9. the run is contiguous in time: each row starts exactly where the previous one ends
    "booking_not_contiguous": """
        SELECT booking_ref::text AS booking_ref, run_index FROM (
            SELECT booking_ref, run_index, window_start,
                   lag(window_end) OVER (PARTITION BY booking_ref ORDER BY run_index) AS prev_end
            FROM capacity_claims) t
        WHERE prev_end IS NOT NULL AND prev_end <> window_start""",
    # 10. only the primary row carries an appointment
    "secondary_row_with_appointment": """
        SELECT claim_id::text AS claim_id FROM capacity_claims WHERE run_index > 0 AND appointment_id IS NOT NULL""",
    # 11. defence in depth next to ex_slot_no_overlap_per_dock: no two active claims on one dock overlap in time
    "overlapping_active_claims_on_a_dock": """
        WITH act AS (SELECT c.claim_id, c.booking_ref, s.dock_id, c.window_start, c.window_end
                     FROM capacity_claims c JOIN appointment_slots s ON s.slot_id = c.slot_id
                     WHERE c.status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS'))
        SELECT a.claim_id::text AS a, b.claim_id::text AS b FROM act a
        JOIN act b ON b.dock_id = a.dock_id AND b.claim_id > a.claim_id AND b.booking_ref <> a.booking_ref
                  AND a.window_start < b.window_end AND b.window_start < a.window_end""",
    # 6. a HELD claim always has an expiry
    "held_claim_without_expiry": """
        SELECT claim_id::text AS claim_id FROM capacity_claims WHERE status = 'HELD' AND expires_at IS NULL""",
}


def violations(conn: Connection) -> dict[str, list[dict]]:
    """Name -> offending rows, only for invariants that are violated. Empty dict means all hold."""
    found: dict[str, list[dict]] = {}
    for name, sql in INVARIANTS.items():
        rows = [dict(r) for r in conn.execute(text(sql)).mappings().all()]
        if rows:
            found[name] = rows
    return found
