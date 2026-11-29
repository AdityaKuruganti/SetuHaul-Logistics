"""Sweeper jobs that change capacity or escalate: hold expiry, overdue requests, cancel prompts, no-shows.

Every item: its own transaction, audit + outbox in that transaction, the shipment row locked with
`FOR UPDATE SKIP LOCKED` (a second sweeper skips what the first is working on; a row the first one already
finished is re-checked under the lock). Lock order is the capacity service's: shipment row first.
Nothing here ever moves a facility stage; stages are only read (`stages.stage_times`).
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import Engine, text

from setuhaul import db
from setuhaul.capacity import results as R
from setuhaul.capacity.service import SYSTEM, Actor, Refusal, expire_hold, mark_no_show_in_tx
from setuhaul.clock import Clock
from setuhaul.config import Settings
from setuhaul.escalations import raise_escalation
from setuhaul.feasibility.facts import load_facility, load_rules
from setuhaul.feasibility.rules import active_rule, local
from setuhaul.ledger import write_audit, write_outbox
from setuhaul.sweeper.runner import SweepReport, cap_rows, run_item
from setuhaul.sweeper.stages import NO_GATE_IN_SQL, stage_times

SWEEPER = Actor(SYSTEM, "sweeper")


def escalated_before(conn, dedupe_key: str) -> bool:
    """True when an escalation with this key exists or ever existed (a RESOLVED one keeps or renames its key).
    "Escalate once" must hold even after ops resolved the first one."""
    prefix = dedupe_key + "#resolved:"  # prefix equality, not LIKE: '_' and '%' in keys must not act as wildcards
    return conn.execute(
        text("SELECT 1 FROM escalations WHERE dedupe_key = :k OR left(dedupe_key, :n) = :p LIMIT 1"),
        {"k": dedupe_key, "p": prefix, "n": len(prefix)}).first() is not None


def _lock_shipment(conn, shipment_id: str) -> bool:
    """FOR UPDATE SKIP LOCKED on the shipment row; False when another sweeper / request has it."""
    return conn.execute(text("SELECT 1 FROM shipments WHERE shipment_id = :s FOR UPDATE SKIP LOCKED"),
                        {"s": shipment_id}).first() is not None


# ------------------------------------------------------------------------------------------------ hold expiry

def hold_expiry(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """HELD and now >= expires_at -> EXPIRED through the capacity service (outbox SLOT_FREED). The idempotency key
    names the attempt (claim + the expiry it is for), so a retry replays and a later hold never collides."""
    with engine.connect() as c:
        rows = c.execute(
            text("SELECT claim_id::text AS claim_id, shipment_id, expires_at FROM capacity_claims "
                 "WHERE status = 'HELD' AND run_index = 0 AND expires_at <= :now ORDER BY expires_at LIMIT :n"),
            {"now": clock.now(), "n": settings.sweeper_batch_limit + 1}).mappings().all()
    for r in cap_rows(rows, settings.sweeper_batch_limit, report, "hold_expiry"):
        def go(r=r) -> str:
            res = expire_hold(engine, clock, settings, actor=SWEEPER,
                              idempotency_key=f"sweep:expire:{r['claim_id']}:{r['expires_at'].isoformat()}",
                              claim_id=r["claim_id"])
            return "EXPIRED" if res.outcome == R.EXPIRED and not res.replayed else "NOOP"
        run_item(report, "hold_expiry", r["shipment_id"], go)


# ------------------------------------------------------------------------------------------- overdue request

def overdue_request(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """REQUESTED and now >= requested_at + request_overdue_min -> escalation E8, once. The claim is never
    cancelled or changed: ops decides."""
    cutoff = clock.now() - timedelta(minutes=settings.request_overdue_min)
    with engine.connect() as c:
        rows = c.execute(
            text("SELECT claim_id::text AS claim_id, shipment_id FROM capacity_claims "
                 "WHERE status = 'REQUESTED' AND run_index = 0 AND requested_at <= :cut "
                 "ORDER BY requested_at LIMIT :n"),
            {"cut": cutoff, "n": settings.sweeper_batch_limit + 1}).mappings().all()
    for r in cap_rows(rows, settings.sweeper_batch_limit, report, "overdue_request"):
        def go(r=r) -> str:
            with db.transaction(engine) as conn:
                claim = conn.execute(
                    text("SELECT shipment_id, status, requested_at, facility_id, window_start FROM capacity_claims "
                         "WHERE claim_id = CAST(:c AS uuid)"), {"c": r["claim_id"]}).mappings().first()
                if claim is None or claim["status"] != "REQUESTED":
                    return "NOOP"
                key = f"E8:REQUEST_OVERDUE:{r['claim_id']}"
                if escalated_before(conn, key):
                    return "NOOP"
                driver = conn.execute(text("SELECT driver_id FROM shipments WHERE shipment_id = :s"),
                                      {"s": claim["shipment_id"]}).scalar_one_or_none()
                raise_escalation(
                    conn, clock, trigger_code="E8", trigger_detail="REQUEST_OVERDUE", shipment_id=claim["shipment_id"],
                    driver_id=driver, dedupe_key=key,
                    handoff={"summary_code": "REQUEST_OVERDUE",
                             "facts": {"claim_id": r["claim_id"], "facility_id": claim["facility_id"],
                                       "window_start": claim["window_start"].isoformat(),
                                       "requested_at": claim["requested_at"].isoformat(),
                                       "overdue_after_min": settings.request_overdue_min},
                             "options_tried": []})
                return "ESCALATED"
        run_item(report, "overdue_request", r["shipment_id"], go)


# ---------------------------------------------------------------------------------------- cancel prompt expiry

def cancel_prompt_expiry(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """Unused cancel token past expires_at -> expired_at set + outbox CANCEL_PROMPT_EXPIRED. The booking is not
    touched (chat later says "No changes made")."""
    with engine.connect() as c:
        rows = c.execute(
            text("SELECT token, shipment_id FROM cancel_confirmations WHERE used_at IS NULL AND expired_at IS NULL "
                 "AND expires_at <= :now ORDER BY expires_at LIMIT :n"),
            {"now": clock.now(), "n": settings.sweeper_batch_limit + 1}).mappings().all()
    for r in cap_rows(rows, settings.sweeper_batch_limit, report, "cancel_prompt_expiry"):
        def go(r=r) -> str:
            with db.transaction(engine) as conn:
                row = conn.execute(
                    text("SELECT token, claim_id::text AS claim_id, shipment_id, created_at FROM cancel_confirmations "
                         "WHERE token = :t AND used_at IS NULL AND expired_at IS NULL AND expires_at <= :now "
                         "FOR UPDATE SKIP LOCKED"), {"t": r["token"], "now": clock.now()}).mappings().first()
                if row is None:
                    return "SKIPPED"
                conn.execute(text("UPDATE cancel_confirmations SET expired_at = :now WHERE token = :t"),
                             {"now": clock.now(), "t": row["token"]})
                write_audit(conn, clock, action="CANCEL_PROMPT_EXPIRED", entity_type="cancel_confirmation",
                            entity_id=row["claim_id"], shipment_id=row["shipment_id"],
                            after={"claim_id": row["claim_id"]})
                write_outbox(conn, clock, event_type="CANCEL_PROMPT_EXPIRED", aggregate_type="capacity_claim",
                             aggregate_id=row["claim_id"], shipment_id=row["shipment_id"],
                             payload={"claim_id": row["claim_id"]},
                             dedupe_key=f"CANCEL_PROMPT_EXPIRED:{row['claim_id']}:{row['created_at'].isoformat()}")
                return "EXPIRED"
        run_item(report, "cancel_prompt_expiry", r["shipment_id"], go)


# ------------------------------------------------------------------------------------------------------ no-show

def no_show_grace_min(conn, facility_id: str, window_start) -> int:
    """NO_SHOW_GRACE_MIN facility rule when active on that local date, else facilities.checkin_grace_min."""
    fac = load_facility(conn, facility_id)
    rule = active_rule(load_rules(conn, facility_id), "NO_SHOW_GRACE_MIN", local(window_start, fac).date())
    if rule is not None:
        try:
            return int(rule.rule_value.strip())
        except ValueError:
            pass  # an unreadable value falls back to the facility column
    return conn.execute(text("SELECT checkin_grace_min FROM facilities WHERE facility_id = :f"),
                        {"f": facility_id}).scalar_one()


def no_show(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """CONFIRMED, no gate-in, now >= slot start + grace -> capacity.mark_no_show + outbox NO_SHOW. Ops rebooks
    through the approval queue (B7)."""
    now = clock.now()
    # The "due" test (grace rule, no gate-in) is in SQL, before the LIMIT, so a backlog of not-yet-due bookings
    # can never crowd out due ones. Same rule as `no_show_grace_min`: the latest active NO_SHOW_GRACE_MIN rule on
    # the booking's local date with a numeric value, else facilities.checkin_grace_min.
    with engine.connect() as c:
        rows = c.execute(
            text(f"""SELECT c.claim_id::text AS claim_id, c.shipment_id, c.facility_id, c.window_start, g.grace
                     FROM capacity_claims c JOIN facilities f ON f.facility_id = c.facility_id
                     CROSS JOIN LATERAL (SELECT COALESCE(
                         (SELECT CASE WHEN r.rule_value ~ '^\\s*[0-9]+\\s*$' THEN trim(r.rule_value)::int END
                          FROM facility_rules r
                          WHERE r.facility_id = c.facility_id AND r.rule_type = 'NO_SHOW_GRACE_MIN' AND r.active_flag
                            AND (r.effective_from IS NULL OR r.effective_from <= (c.window_start AT TIME ZONE f.timezone)::date)
                            AND (r.effective_to IS NULL OR r.effective_to >= (c.window_start AT TIME ZONE f.timezone)::date)
                          ORDER BY r.effective_from DESC NULLS LAST, r.rule_id DESC LIMIT 1),
                         f.checkin_grace_min) AS grace) g
                     WHERE c.status = 'CONFIRMED' AND c.run_index = 0
                       AND c.window_start + make_interval(mins => g.grace) <= :now
                       AND {NO_GATE_IN_SQL}
                     ORDER BY c.window_start LIMIT :n"""),
            {"now": now, "n": settings.sweeper_batch_limit + 1}).mappings().all()
    due = [(r, r["grace"]) for r in cap_rows(list(rows), settings.sweeper_batch_limit, report, "no_show")]
    for r, grace in due:
        def go(r=r, grace=grace) -> str:
            try:
                with db.transaction(engine) as conn:
                    if not _lock_shipment(conn, r["shipment_id"]):
                        return "SKIPPED"
                    still = conn.execute(
                        text("SELECT 1 FROM capacity_claims WHERE claim_id = CAST(:c AS uuid) AND status = 'CONFIRMED'"),
                        {"c": r["claim_id"]}).first()
                    arrived = stage_times(conn, [r["shipment_id"]]).get(r["shipment_id"], {}).get("gate_in")
                    if still is None or arrived is not None:
                        return "NOOP"
                    res = mark_no_show_in_tx(conn, clock, settings, actor=SWEEPER, claim_id=r["claim_id"])
                    write_outbox(conn, clock, event_type="NO_SHOW", aggregate_type="capacity_claim",
                                 aggregate_id=r["claim_id"], shipment_id=r["shipment_id"],
                                 payload={"claim_id": r["claim_id"], "facility_id": r["facility_id"],
                                          "window_start": r["window_start"], "grace_min": grace,
                                          "slot_count": res.slot_count},
                                 dedupe_key=f"NO_SHOW:{r['claim_id']}")
                    return "NO_SHOW"
            except Refusal:
                return "NOOP"  # the booking moved on between the read and the lock
        run_item(report, "no_show", r["shipment_id"], go)
