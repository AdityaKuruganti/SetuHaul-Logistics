"""Waiting-list sweeper jobs: offer expiry, cleanup, and `process_waitlists` (make offers).

An offer reserves nothing. Per window (facility + run start) one advisory try-lock plus FOR UPDATE on the
entries keeps two sweepers from offering twice. FIFO with no head-of-line blocking (open question Q9): the offer
goes to the FIRST entry in FIFO order whose load fits a currently free feasible run in the window. An entry that
is feasible but has no free run keeps its place and is offered first as soon as a run that fits it frees. An
entry that can no longer work at all is EXPIRED (NOT_FEASIBLE) and the next one is looked at. One OFFERED entry
per window at a time.
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import Engine, text

from setuhaul import db
from setuhaul.clock import Clock
from setuhaul.config import Settings
from setuhaul.ledger import write_audit, write_outbox
from setuhaul.sweeper.runner import SweepReport, cap_rows, run_item
from setuhaul.waitlist.service import assess_window, end_entry


def offer_expiry(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """OFFERED and now >= offer_expires_at -> EXPIRED (reason OFFER_EXPIRED). The next in line is offered in the
    same sweep by `process_waitlists`."""
    with engine.connect() as c:
        rows = c.execute(text("SELECT id, shipment_id FROM waitlist_entries WHERE status = 'OFFERED' "
                              "AND offer_expires_at <= :now ORDER BY offer_expires_at LIMIT :n"),
                         {"now": clock.now(), "n": settings.sweeper_batch_limit + 1}).mappings().all()
    for r in cap_rows(list(rows), settings.sweeper_batch_limit, report, "waitlist_offer_expiry"):
        def go(r=r) -> str:
            with db.transaction(engine) as conn:
                entry = conn.execute(
                    text("SELECT * FROM waitlist_entries WHERE id = :i AND status = 'OFFERED' "
                         "AND offer_expires_at <= :now FOR UPDATE SKIP LOCKED"),
                    {"i": r["id"], "now": clock.now()}).mappings().first()
                if entry is None:
                    return "SKIPPED"
                return "EXPIRED" if end_entry(conn, clock, dict(entry), "EXPIRED", "OFFER_EXPIRED",
                                              "WAITLIST_OFFER_EXPIRED") else "NOOP"
        run_item(report, "waitlist_offer_expiry", r["shipment_id"], go)


def cleanup(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """Entries of shipments that became CANCELLED / COMPLETED, or that got a confirmed booking in the window ->
    CANCELLED."""
    with engine.connect() as c:
        rows = c.execute(text("""
            SELECT w.id, w.shipment_id,
                   CASE WHEN s.current_status IN ('CANCELLED','COMPLETED') THEN 'SHIPMENT_ENDED'
                        ELSE 'BOOKING_CONFIRMED' END AS reason
            FROM waitlist_entries w JOIN shipments s ON s.shipment_id = w.shipment_id
            WHERE w.status IN ('WAITING','OFFERED')
              AND (s.current_status IN ('CANCELLED','COMPLETED')
                   OR EXISTS (SELECT 1 FROM capacity_claims c WHERE c.shipment_id = w.shipment_id
                              AND c.run_index = 0 AND c.status IN ('CONFIRMED','IN_PROGRESS')
                              AND c.facility_id = w.facility_id
                              AND c.window_start < w.window_end AND c.window_end > w.window_start))
            ORDER BY w.id LIMIT :n"""), {"n": settings.sweeper_batch_limit + 1}).mappings().all()
    for r in cap_rows(list(rows), settings.sweeper_batch_limit, report, "waitlist_cleanup"):
        def go(r=r) -> str:
            with db.transaction(engine) as conn:
                entry = conn.execute(text("SELECT * FROM waitlist_entries WHERE id = :i AND status IN "
                                          "('WAITING','OFFERED') FOR UPDATE SKIP LOCKED"), {"i": r["id"]}).mappings().first()
                if entry is None:
                    return "SKIPPED"
                return "CANCELLED" if end_entry(conn, clock, dict(entry), "CANCELLED", r["reason"],
                                                "WAITLIST_CANCELLED") else "NOOP"
        run_item(report, "waitlist_cleanup", r["shipment_id"], go)


def process_waitlists(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """For each window with WAITING entries and no current OFFERED entry: offer the first in line a free feasible
    run (OFFERED + WAITLIST_OFFER). Reserves nothing."""
    with engine.connect() as c:
        windows = c.execute(text("""
            SELECT facility_id, window_start, (array_agg(shipment_id ORDER BY joined_at, id))[1] AS first_shipment
            FROM waitlist_entries WHERE status IN ('WAITING','OFFERED')
            GROUP BY facility_id, window_start
            HAVING bool_or(status = 'WAITING') AND NOT bool_or(status = 'OFFERED')
            ORDER BY window_start, facility_id LIMIT :n"""), {"n": settings.sweeper_batch_limit + 1}).mappings().all()
    for w in cap_rows(list(windows), settings.sweeper_batch_limit, report, "process_waitlists"):
        def go(w=w) -> list[str]:
            outcomes: list[str] = []
            with db.transaction(engine) as conn:
                got = conn.execute(text("SELECT pg_try_advisory_xact_lock(hashtext(:k))"),
                                   {"k": f"waitlist-window:{w['facility_id']}:{w['window_start'].isoformat()}"}).scalar_one()
                if not got:
                    return ["SKIPPED"]
                entries = [dict(e) for e in conn.execute(
                    text("SELECT * FROM waitlist_entries WHERE facility_id = :f AND window_start = :ws "
                         "AND status IN ('WAITING','OFFERED') ORDER BY joined_at, id FOR UPDATE"),
                    {"f": w["facility_id"], "ws": w["window_start"]}).mappings()]
                if any(e["status"] == "OFFERED" for e in entries):
                    return ["NOOP"]
                now = clock.now()
                for e in entries:
                    a = assess_window(conn, clock, settings, e["shipment_id"], e["facility_id"], e["window_start"])
                    if not a.feasible_runs:
                        if end_entry(conn, clock, e, "EXPIRED", "NOT_FEASIBLE", "WAITLIST_EXPIRED"):
                            outcomes.append("EXPIRED_NOT_FEASIBLE")
                        continue
                    if a.free_runs:
                        expires = now + timedelta(minutes=settings.waitlist_offer_min)
                        slot_id = a.free_runs[0][0].slot_id
                        moved = conn.execute(
                            text("UPDATE waitlist_entries SET status = 'OFFERED', offered_at = :now, "
                                 "offer_expires_at = :exp, offered_slot_id = :slot, reason_code = NULL "
                                 "WHERE id = :id AND status = 'WAITING' RETURNING id"),
                            {"now": now, "exp": expires, "slot": slot_id, "id": e["id"]}).first()
                        if moved is None:
                            break  # the entry changed under us (left / cancelled): the next sweep decides again
                        write_audit(conn, clock, action="WAITLIST_OFFERED", entity_type="waitlist_entry",
                                    entity_id=str(e["id"]), shipment_id=e["shipment_id"], before={"status": "WAITING"},
                                    after={"status": "OFFERED", "offer_expires_at": expires})
                        write_outbox(conn, clock, event_type="WAITLIST_OFFER", aggregate_type="waitlist_entry",
                                     aggregate_id=str(e["id"]), shipment_id=e["shipment_id"],
                                     payload={"entry_id": e["id"], "facility_id": e["facility_id"],
                                              "window_start": e["window_start"], "window_end": e["window_end"],
                                              "offer_expires_at": expires, "offered_slot_id": slot_id},
                                     dedupe_key=f"WAITLIST_OFFER:{e['id']}:{now.isoformat()}")
                        outcomes.append("OFFERED")
                        break  # one offer per window at a time
                    # feasible but nothing free that fits this entry: it keeps its place, look at the next one
            return outcomes or ["NOOP"]
        run_item(report, "process_waitlists", w["first_shipment"], go)
