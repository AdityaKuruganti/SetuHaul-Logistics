"""The 15 agent tools: `fn(ctx, args) -> output model`. Plain code, no LLM, no booking rules.

Every tool: ownership first (a load / claim / token / entry of another driver is NOT_YOUR_SHIPMENT and nothing is
written), then it calls the B2 / B3 / B4 / B5 / B6 service that owns the rule. Args are already validated by the
dispatcher (`registry.call_tool`). Writes use the idempotency key `chat:{message_id}:{tool}:{hash(args)}`.
Outputs hold driver-safe fields only: options show the dock; a held or requested booking is not confirmed (ops may change the dock on confirm); no priorities, no other drivers.
"""
from __future__ import annotations

import hashlib
import re
import logging
from datetime import timedelta

from sqlalchemy import text

from setuhaul import db
from setuhaul.agent_tools import common as C
from setuhaul.agent_tools import schemas as S
from setuhaul.agent_tools.context import ToolContext
from setuhaul.capacity import (
    DRIVER, Actor, cancel_booking as cap_cancel, hold_window as cap_hold, prepare_cancel as cap_prepare,
    release_hold as cap_release, request_booking as cap_request,
)
from setuhaul.capacity import results as R
from setuhaul.capacity.results import WindowOption
from setuhaul.capacity.queries import order_gate
from setuhaul.escalations import raise_escalation
from setuhaul.eta.service import estimate_eta
from setuhaul.feasibility.facts import load_facts
from setuhaul.feasibility.recheck import recheck_run
from setuhaul.ledger import write_audit
from setuhaul.pickups.service import record_pickup
from setuhaul.scheduling.suggest import suggest_slots
from setuhaul.waitlist import accept_offer as wl_accept, join_waitlist as wl_join, position_of
from setuhaul.waitlist.service import load_entry

NOT_YOUR_BOOKING = "NOT_YOUR_BOOKING"
_TOKEN = re.compile(S.TOKEN_RE)


def _actor(ctx: ToolContext) -> Actor:
    return Actor(DRIVER, ctx.driver_id)


def _fail(out_cls, outcome: str, *reasons: str, **kw):
    return out_cls(outcome=outcome, reasons=list(reasons) or [outcome], **kw)


def _unresolved(out_cls, res: C.Resolved):
    return _fail(out_cls, res.outcome, *res.reasons)


def _schema_error(out_cls, *fields: str):
    return out_cls(outcome="SCHEMA_ERROR", field_errors=[S.FieldError(field=f, code="invalid") for f in fields])


def _map(outcome: str) -> str:
    return C.NOT_YOUR_SHIPMENT if outcome == NOT_YOUR_BOOKING else outcome


def _action_out(out_cls, res: R.CapacityResult, ctx: ToolContext, **extra):
    """CapacityResult -> a driver-safe BookingActionOut subclass. The dock never appears here."""
    tz = C.facility_tz(ctx.engine, res.facility_id)
    return out_cls(
        outcome=_map(res.outcome), reasons=list(res.reasons), replayed=res.replayed, shipment_id=res.shipment_id,
        claim_id=res.claim_id, status=res.status, window_start=C.local(res.window_start, tz),
        window_end=C.local(res.window_end, tz), slot_count=res.slot_count if res.window_start else None,
        expires_at=C.local(res.expires_at, tz), warnings=list(res.warnings),
        needs_manual_approval=res.needs_manual_approval,
        alternatives=[C.option_out(a, tz) for a in res.alternatives], escalation_id=res.escalation_id, **extra)


# ============================================================================================ read tools
def get_driver_context(ctx: ToolContext, args: S.GetDriverContextIn) -> S.GetDriverContextOut:
    s = ctx.settings
    with ctx.engine.connect() as conn:
        opened = C.open_shipments(conn, ctx.driver_id)
        cancelled = conn.execute(
            text(C._SHIP_SQL + "s.driver_id = :d AND s.current_status = 'CANCELLED' AND s.updated_at >= :since "
                               "ORDER BY s.shipment_id"),
            {"d": ctx.driver_id, "since": ctx.clock.now() - timedelta(hours=s.recently_cancelled_hours)}).mappings().all()
        shipments = []
        for ship, recent in [(x, False) for x in opened] + [(C._ship(r), True) for r in cancelled]:
            booking, _ = C.current_booking(conn, ship, s)
            shipments.append(S.ShipmentSummary(
                shipment_id=ship.shipment_id, order_reference=ship.order_reference,
                destination_facility_id=ship.facility_id, destination_name=ship.facility_name, status=ship.status,
                recently_cancelled=recent, booking=booking))
    if not opened:
        return S.GetDriverContextOut(outcome="NO_OPEN_SHIPMENT", reasons=["NO_OPEN_SHIPMENT"], shipments=shipments)
    many = len(opened) > 1
    return S.GetDriverContextOut(outcome="NEEDS_SHIPMENT_CHOICE" if many else "OK", shipments=shipments,
                                 needs_shipment_choice=many)


def _eta_and_risk(conn, ctx: ToolContext, ship: C.Shipment):
    """(eta estimate | None, risk, reasons, the booking checked). Risk = B3 re-check of the current booking with
    the latest ETA: OK / AT_RISK / NO_BOOKING."""
    try:
        bundle = load_facts(conn, ship.shipment_id)
    except LookupError:
        return None, "NO_BOOKING", [], None
    now = ctx.clock.now()
    eta = estimate_eta(bundle.shipment, bundle.eta_updates, now, ctx.settings)
    found = C.active_claim_slots(conn, ship.shipment_id, ("HELD", "REQUESTED", "CONFIRMED"))
    if found is None:
        return eta, "NO_BOOKING", [], None
    fresh = recheck_run(conn, bundle, found[1], eta, now, ctx.settings)
    return eta, ("OK" if fresh.feasible else "AT_RISK"), list(fresh.reasons), found[0]


def get_booking_status(ctx: ToolContext, args: S.GetBookingStatusIn) -> S.GetBookingStatusOut:
    with ctx.engine.connect() as conn:
        res = C.resolve_shipment(conn, ctx, args.shipment_id)
        if res.shipment is None:
            return _unresolved(S.GetBookingStatusOut, res)
        ship = res.shipment
        booking, others = C.current_booking(conn, ship, ctx.settings)
        eta = None
        if ship.status != "CANCELLED":
            try:
                b = load_facts(conn, ship.shipment_id)
                eta = C.eta_view(estimate_eta(b.shipment, b.eta_updates, ctx.clock.now(), ctx.settings), ship.tz)
            except LookupError:
                pass
        entry = conn.execute(
            text("SELECT * FROM waitlist_entries WHERE shipment_id = :s AND status IN ('WAITING','OFFERED') "
                 "ORDER BY joined_at DESC, id DESC LIMIT 1"), {"s": ship.shipment_id}).mappings().first()
        wl = None
        if entry is not None:
            e = dict(entry)
            wl = S.WaitlistView(entry_id=e["id"], status=e["status"], position=position_of(conn, e),
                                window_start=C.local(e["window_start"], ship.tz), window_end=C.local(e["window_end"], ship.tz),
                                offer_expires_at=C.local(e["offer_expires_at"], ship.tz) if e["status"] == "OFFERED" else None)
        pending = conn.execute(
            text("SELECT max(expires_at) FROM cancel_confirmations WHERE shipment_id = :s AND actor_ref = :d "
                 "AND used_at IS NULL AND expires_at > :now"),
            {"s": ship.shipment_id, "d": ctx.driver_id, "now": ctx.clock.now()}).scalar_one()
    out = S.GetBookingStatusOut(outcome="OK", shipment_id=ship.shipment_id, order_reference=ship.order_reference,
                                shipment_status=ship.status, booking=booking, latest_eta=eta, waitlist=wl,
                                pending_cancel_expires_at=C.local(pending, ship.tz))
    if others:  # a rebook in progress: the confirmed booking is still the driver's until ops swaps it
        out.reasons = ["OTHER_ACTIVE_BOOKING:" + o.state for o in others]
    return out


def check_booking_risk(ctx: ToolContext, args: S.CheckBookingRiskIn) -> S.CheckBookingRiskOut:
    with ctx.engine.connect() as conn:
        res = C.resolve_shipment(conn, ctx, args.shipment_id)
        if res.shipment is None:
            return _unresolved(S.CheckBookingRiskOut, res)
        ship = res.shipment
        eta, risk, reasons, _ = _eta_and_risk(conn, ctx, ship)
        booking, _ = C.current_booking(conn, ship, ctx.settings)
    return S.CheckBookingRiskOut(outcome=risk, reasons=reasons, shipment_id=ship.shipment_id, booking_risk=risk,
                                 latest_eta=C.eta_view(eta, ship.tz) if eta else None, booking=booking)


# ============================================================================================ pickup, ETA
def confirm_pickup(ctx: ToolContext, args: S.ConfirmPickupIn) -> S.ConfirmPickupOut:
    s = ctx.settings
    if args.reported_order_reference is not None and not re.fullmatch(s.order_reference_pattern, args.reported_order_reference):
        return _schema_error(S.ConfirmPickupOut, "reported_order_reference")
    now = ctx.clock.now()
    departure = args.departure_ts or now
    if departure > now + timedelta(minutes=s.driver_report_future_tolerance_min):
        return _fail(S.ConfirmPickupOut, "INVALID_ARGUMENT", "DEPARTURE_IN_FUTURE")
    with ctx.engine.connect() as conn:
        res = C.resolve_shipment(conn, ctx, args.shipment_id)
    if res.shipment is None:
        return _unresolved(S.ConfirmPickupOut, res)
    if res.shipment.status in C.CLOSED_STATUSES:
        return _fail(S.ConfirmPickupOut, "SHIPMENT_CLOSED", "SHIPMENT_" + res.shipment.status,
                     shipment_id=res.shipment.shipment_id)
    with db.transaction(ctx.engine) as conn:
        r = record_pickup(conn, ctx.clock, shipment_id=res.shipment.shipment_id, source="DRIVER_CHAT",
                          departure_ts=departure, reported_order_reference=args.reported_order_reference,
                          recorded_by=ctx.driver_id, idempotency_key=C.idempotency_key(ctx, "confirm_pickup", args))
    return S.ConfirmPickupOut(outcome=r.outcome, shipment_id=res.shipment.shipment_id, escalation_id=r.escalation_id,
                              replayed=r.replayed)


def record_eta_update(ctx: ToolContext, args: S.RecordEtaUpdateIn) -> S.RecordEtaUpdateOut:
    s = ctx.settings
    bad = []
    if args.note is not None and len(args.note) > s.eta_note_max_chars:
        bad.append("note")
    if args.delay_minutes is not None and args.delay_minutes > s.max_delay_minutes:
        bad.append("delay_minutes")
    if bad:
        return _schema_error(S.RecordEtaUpdateOut, *bad)
    now = ctx.clock.now()
    with ctx.engine.connect() as conn:
        res = C.resolve_shipment(conn, ctx, args.shipment_id)
    if res.shipment is None:
        return _unresolved(S.RecordEtaUpdateOut, res)
    ship = res.shipment
    if ship.status in C.CLOSED_STATUSES:
        return _fail(S.RecordEtaUpdateOut, "SHIPMENT_CLOSED", "SHIPMENT_" + ship.status, shipment_id=ship.shipment_id)
    if args.declared_eta_ts is not None:
        declared = args.declared_eta_ts
    elif ship.original_eta_ts is None:
        return _fail(S.RecordEtaUpdateOut, "INVALID_ARGUMENT", "NO_PLANNED_ETA", shipment_id=ship.shipment_id)
    else:
        declared = ship.original_eta_ts + timedelta(minutes=args.delay_minutes)
    if declared < now - timedelta(minutes=s.eta_past_tolerance_min):
        return _fail(S.RecordEtaUpdateOut, "INVALID_ARGUMENT", "ETA_IN_PAST", shipment_id=ship.shipment_id)
    if declared > now + timedelta(minutes=s.max_delay_minutes):
        return _fail(S.RecordEtaUpdateOut, "INVALID_ARGUMENT", "ETA_TOO_FAR", shipment_id=ship.shipment_id)
    key = C.idempotency_key(ctx, "record_eta_update", args)
    eta_id = "ETA-" + now.strftime("%Y%m%d%H%M%S") + "-" + hashlib.sha256(key.encode()).hexdigest()[:10].upper()
    with db.transaction(ctx.engine) as conn:
        conn.execute(text("SELECT 1 FROM shipments WHERE shipment_id = :s FOR UPDATE"), {"s": ship.shipment_id})
        # same message + same arguments = same row: replay by the deterministic id suffix
        prior = conn.execute(text("SELECT eta_update_id FROM eta_updates WHERE shipment_id = :s AND eta_update_id LIKE :p"),
                             {"s": ship.shipment_id, "p": "ETA-%-" + eta_id[-10:]}).scalar_one_or_none()
        if prior is None:
            conn.execute(
                text("INSERT INTO eta_updates (eta_update_id, shipment_id, source_type, reported_by_driver_id, declared_eta_ts, "
                     "confidence_code, delay_reason_code, note, created_at) VALUES (:id, :s, 'DRIVER_DECLARED', :d, :eta, :c, :r, :n, :now)"),
                {"id": eta_id, "s": ship.shipment_id, "d": ctx.driver_id, "eta": declared, "c": args.confidence,
                 "r": args.delay_reason_code, "n": args.note, "now": now})
            write_audit(conn, ctx.clock, action="ETA_DECLARED", entity_type="eta_update", entity_id=eta_id,
                        shipment_id=ship.shipment_id, actor_type="DRIVER", actor_ref=ctx.driver_id,
                        after={"declared_eta_ts": declared, "confidence": args.confidence,
                               "delay_reason_code": args.delay_reason_code})
        eta, risk, reasons, _ = _eta_and_risk(conn, ctx, ship)
    return S.RecordEtaUpdateOut(outcome="RECORDED", shipment_id=ship.shipment_id, replayed=prior is not None,
                                effective_eta=C.eta_view(eta, ship.tz) if eta else None, booking_risk=risk,
                                risk_reasons=reasons)


# ============================================================================================ options, holds
def search_window_options(ctx: ToolContext, args: S.SearchWindowOptionsIn) -> S.SearchWindowOptionsOut:
    now = ctx.clock.now()
    with ctx.engine.connect() as conn:
        res = C.resolve_shipment(conn, ctx, args.shipment_id)
        if res.shipment is None:
            return _unresolved(S.SearchWindowOptionsOut, res)
        ship = res.shipment
        _, gate = order_gate(conn, ship.shipment_id, lock=False)
        if gate:
            return _fail(S.SearchWindowOptionsOut, "ORDER_NOT_BOOKABLE", *gate, shipment_id=ship.shipment_id)
        after = max(args.after, now) if args.after else now
        # the SAME engine as the ops "Suggest best slot" button: the two can never disagree
        # distinct_starts: the driver chooses a time (ops assigns the dock), so never list one time on several docks
        found = suggest_slots(conn, ship.shipment_id, now, ctx.settings, limit=ctx.settings.max_options_shown,
                              after=after, before=args.before, distinct_starts=True)
    eta_point = C.local(found.get("eta_point"), ship.tz)
    slot_minutes = ctx.settings.slot_minutes_for(ship.facility_id)
    options = [C.option_out(
        WindowOption(facility_id=o["facility_id"], window_start=o["window_start"], window_end=o["window_end"],
                     free_slots=1, warnings=tuple(o["warnings"]), needs_manual_approval=o["needs_manual_approval"],
                     slot_count=o["slot_count"], dock_id=o["dock_id"]),
        ship.tz, dock_code=o["dock_code"], reasons=[x for x in o["reasons"] if "priority" not in x.lower()],  # drivers never see priority
        slot_minutes=slot_minutes, rank=o["rank"])
        for o in found.get("options", [])]
    if not options:
        return S.SearchWindowOptionsOut(outcome="NO_FEASIBLE_WINDOW",
                                        reasons=list(found.get("reasons") or ["NO_FEASIBLE_WINDOW"]),
                                        shipment_id=ship.shipment_id, eta_point=eta_point)
    return S.SearchWindowOptionsOut(outcome="OPTIONS", shipment_id=ship.shipment_id, options=options,
                                    best_option_id=options[0].option_id, eta_point=eta_point)


def _decode_for(ship: C.Shipment, option_id: str):
    decoded = C.decode_option_id(option_id)
    if decoded is None:
        return None, ("OPTION_MALFORMED",)
    if decoded[0] != ship.facility_id:
        return None, ("OPTION_WRONG_FACILITY",)
    return decoded, ()


def hold_window(ctx: ToolContext, args: S.HoldWindowIn) -> S.HoldWindowOut:
    with ctx.engine.connect() as conn:
        res = C.resolve_shipment(conn, ctx, args.shipment_id)
    if res.shipment is None:
        return _unresolved(S.HoldWindowOut, res)
    decoded, bad = _decode_for(res.shipment, args.option_id)
    if decoded is None:
        return _fail(S.HoldWindowOut, "INVALID_OPTION", *bad, shipment_id=res.shipment.shipment_id)
    out = cap_hold(ctx.engine, ctx.clock, ctx.settings, actor=_actor(ctx),
                   idempotency_key=C.idempotency_key(ctx, "hold_window", args),
                   shipment_id=res.shipment.shipment_id, facility_id=decoded[0], window_start=decoded[1],
                   dock_id=decoded[2])
    return _action_out(S.HoldWindowOut, out, ctx)


def request_booking(ctx: ToolContext, args: S.RequestBookingIn) -> S.RequestBookingOut:
    with ctx.engine.connect() as conn:
        t = C.resolve_claim(conn, ctx, args.shipment_id, args.claim_id, ("HELD",))
    if t.outcome:
        return _fail(S.RequestBookingOut, t.outcome, *t.reasons, shipment_id=t.shipment.shipment_id if t.shipment else None)
    out = cap_request(ctx.engine, ctx.clock, ctx.settings, actor=_actor(ctx),
                      idempotency_key=C.idempotency_key(ctx, "request_booking", {"claim_id": t.claim_id}), claim_id=t.claim_id)
    return _action_out(S.RequestBookingOut, out, ctx)


def release_hold(ctx: ToolContext, args: S.ReleaseHoldIn) -> S.ReleaseHoldOut:
    with ctx.engine.connect() as conn:
        t = C.resolve_claim(conn, ctx, args.shipment_id, args.claim_id, ("HELD",))
    if t.outcome:
        return _fail(S.ReleaseHoldOut, t.outcome, *t.reasons, shipment_id=t.shipment.shipment_id if t.shipment else None)
    out = cap_release(ctx.engine, ctx.clock, ctx.settings, actor=_actor(ctx),
                      idempotency_key=C.idempotency_key(ctx, "release_hold", {"claim_id": t.claim_id}), claim_id=t.claim_id)
    return _action_out(S.ReleaseHoldOut, out, ctx)


# ============================================================================================ cancel
def prepare_cancel(ctx: ToolContext, args: S.PrepareCancelIn) -> S.PrepareCancelOut:
    with ctx.engine.connect() as conn:
        t = C.resolve_claim(conn, ctx, args.shipment_id, args.claim_id, ("REQUESTED", "CONFIRMED", "IN_PROGRESS"))
    if t.outcome:
        return _fail(S.PrepareCancelOut, t.outcome, *t.reasons, shipment_id=t.shipment.shipment_id if t.shipment else None)
    out = cap_prepare(ctx.engine, ctx.clock, ctx.settings, actor=_actor(ctx),
                      idempotency_key=C.idempotency_key(ctx, "prepare_cancel", {"claim_id": t.claim_id}), claim_id=t.claim_id)
    tz = C.facility_tz(ctx.engine, out.facility_id)
    impact = None
    if out.impact:
        i = out.impact
        impact = S.ImpactView(status=i["status"], window_start=C.local(i["window_start"], tz),
                              window_end=C.local(i["window_end"], tz), slot_count=i["slot_count"],
                              load_left_without_slot=i["load_left_without_slot"])
    return _action_out(S.PrepareCancelOut, out, ctx, token=out.token, token_expires_at=C.local(out.token_expires_at, tz),
                       impact=impact)


def cancel_booking(ctx: ToolContext, args: S.CancelBookingIn) -> S.CancelBookingOut:
    """No arguments. Cancels only with the token the graph holds AND the driver's explicit YES (both from `ctx`)."""
    token = ctx.pending_cancel_token
    if not token:
        return _fail(S.CancelBookingOut, "TOKEN_INVALID", "NO_PENDING_CANCEL")
    with ctx.engine.connect() as conn:
        row = conn.execute(
            text("SELECT t.shipment_id, s.driver_id FROM cancel_confirmations t JOIN shipments s ON s.shipment_id = t.shipment_id "
                 "WHERE t.token = :t"), {"t": token}).mappings().first()
    if row is None:
        return _fail(S.CancelBookingOut, "TOKEN_INVALID", "TOKEN_NOT_FOUND")
    if row["driver_id"] != ctx.driver_id:
        return _fail(S.CancelBookingOut, C.NOT_YOUR_SHIPMENT)
    if ctx.explicit_yes is not True:
        return _fail(S.CancelBookingOut, "TOKEN_INVALID", "EXPLICIT_YES_REQUIRED", shipment_id=row["shipment_id"])
    out = cap_cancel(ctx.engine, ctx.clock, ctx.settings, actor=_actor(ctx),
                     idempotency_key=C.idempotency_key(ctx, "cancel_booking", {"token_ref": hashlib.sha256(token.encode()).hexdigest()[:12]}),
                     token=token, explicit_yes=True)
    return _action_out(S.CancelBookingOut, out, ctx)


# ============================================================================================ waiting list
def join_waitlist(ctx: ToolContext, args: S.JoinWaitlistIn) -> S.JoinWaitlistOut:
    with ctx.engine.connect() as conn:
        res = C.resolve_shipment(conn, ctx, args.shipment_id)
    if res.shipment is None:
        return _unresolved(S.JoinWaitlistOut, res)
    decoded, bad = _decode_for(res.shipment, args.option_id)
    if decoded is None:
        return _fail(S.JoinWaitlistOut, "INVALID_OPTION", *bad, shipment_id=res.shipment.shipment_id)
    r = wl_join(ctx.engine, ctx.clock, ctx.settings, actor=_actor(ctx), shipment_id=res.shipment.shipment_id,
                facility_id=decoded[0], window_start=decoded[1],
                idempotency_key=C.idempotency_key(ctx, "join_waitlist", args))
    tz = res.shipment.tz
    return S.JoinWaitlistOut(outcome=_map(r.outcome), reasons=list(r.reasons), replayed=r.replayed,
                             shipment_id=res.shipment.shipment_id, entry_id=r.entry_id, position=r.position,
                             window_start=C.local(r.window_start, tz), window_end=C.local(r.window_end, tz))


def accept_offer(ctx: ToolContext, args: S.AcceptOfferIn) -> S.AcceptOfferOut:
    with ctx.engine.connect() as conn:
        if args.entry_id is not None:
            entry = load_entry(conn, args.entry_id)
            ship = C.load_shipment(conn, entry["shipment_id"]) if entry else None
            if ship is None or ship.driver_id != ctx.driver_id:
                return _fail(S.AcceptOfferOut, C.NOT_YOUR_SHIPMENT)
            if ctx.shipment_id and ctx.shipment_id != ship.shipment_id:
                return _fail(S.AcceptOfferOut, C.SHIPMENT_MISMATCH)
            entry_id = args.entry_id
        else:
            res = C.resolve_shipment(conn, ctx, args.shipment_id)
            if res.shipment is None:
                return _unresolved(S.AcceptOfferOut, res)
            ship = res.shipment
            entry_id = conn.execute(
                text("SELECT id FROM waitlist_entries WHERE shipment_id = :s AND status = 'OFFERED' ORDER BY joined_at, id LIMIT 1"),
                {"s": ship.shipment_id}).scalar_one_or_none()
            if entry_id is None:
                return _fail(S.AcceptOfferOut, "NOT_OFFERED", "NO_OPEN_OFFER", shipment_id=ship.shipment_id)
    if args.shipment_id and args.shipment_id != ship.shipment_id:
        return _fail(S.AcceptOfferOut, C.SHIPMENT_MISMATCH)
    C._tag_span(ship.shipment_id)
    r = wl_accept(ctx.engine, ctx.clock, ctx.settings, actor=_actor(ctx), entry_id=entry_id,
                  idempotency_key=C.idempotency_key(ctx, "accept_offer", {"entry_id": entry_id}))
    tz = ship.tz
    held = r.outcome == "HELD"
    return S.AcceptOfferOut(
        outcome=_map(r.outcome), reasons=list(r.reasons), replayed=r.replayed, shipment_id=ship.shipment_id,
        entry_id=entry_id, claim_id=r.claim_id, status="HELD" if held else None,
        window_start=C.local(r.window_start, tz), window_end=C.local(r.window_end, tz),
        expires_at=C.local(r.hold_expires_at, tz))


# ============================================================================================ facility, escalation
def report_facility_status(ctx: ToolContext, args: S.ReportFacilityStatusIn) -> S.ReportFacilityStatusOut:
    """Stores the driver's own report beside the official record. NEVER writes facility_events, facility_checkins,
    shipment status or claims: only gate / dock staff and ops move a stage."""
    s = ctx.settings
    now = ctx.clock.now()
    when = args.reported_time or now
    if when > now + timedelta(minutes=s.driver_report_future_tolerance_min):
        return _fail(S.ReportFacilityStatusOut, "INVALID_ARGUMENT", "REPORTED_TIME_IN_FUTURE")
    with ctx.engine.connect() as conn:
        res = C.resolve_shipment(conn, ctx, args.shipment_id)
        if res.shipment is None:
            return _unresolved(S.ReportFacilityStatusOut, res)
        ship = res.shipment
        if ship.status == "CANCELLED":
            return _fail(S.ReportFacilityStatusOut, "SHIPMENT_CLOSED", "SHIPMENT_CANCELLED", shipment_id=ship.shipment_id)
        dock_code = None
        if args.dock_code:
            dock_code = conn.execute(
                text("SELECT dock_code FROM docks WHERE facility_id = :f AND upper(dock_code) = upper(:c)"),
                {"f": ship.facility_id, "c": args.dock_code}).scalar_one_or_none()
            if dock_code is None:
                return _fail(S.ReportFacilityStatusOut, "INVALID_ARGUMENT", "UNKNOWN_DOCK", shipment_id=ship.shipment_id)
        chat_id = conn.execute(text("SELECT chat_message_id FROM chat_messages WHERE chat_message_id = :m"),
                               {"m": ctx.message_id}).scalar_one_or_none()
    key = C.idempotency_key(ctx, "report_facility_status", args)
    with db.transaction(ctx.engine) as conn:
        row = conn.execute(
            text("INSERT INTO driver_facility_reports (shipment_id, driver_id, facility_id, report_type, reported_ts, received_at, "
                 "reported_dock_code, chat_message_id, idempotency_key) VALUES (:s, :d, :f, :t, :ts, :now, :dock, :m, :k) "
                 "ON CONFLICT (idempotency_key) DO NOTHING RETURNING id"),
            {"s": ship.shipment_id, "d": ctx.driver_id, "f": ship.facility_id, "t": args.status, "ts": when, "now": now,
             "dock": dock_code, "m": chat_id, "k": key}).first()
        replayed = row is None
        if replayed:
            row = conn.execute(text("SELECT id FROM driver_facility_reports WHERE idempotency_key = :k"), {"k": key}).first()
        else:
            write_audit(conn, ctx.clock, action="DRIVER_FACILITY_REPORT", entity_type="driver_facility_report",
                        entity_id=str(row.id), shipment_id=ship.shipment_id, actor_type="DRIVER", actor_ref=ctx.driver_id,
                        after={"report_type": args.status})
    return S.ReportFacilityStatusOut(outcome="RECORDED", shipment_id=ship.shipment_id, report_id=row.id, replayed=replayed,
                                     report_type=args.status, noted_at=C.local(when, ship.tz), dock_code=dock_code)


log = logging.getLogger(__name__)
_FACT_VALUE = re.compile(S.TOKEN_RE)


def escalate_to_ops(ctx: ToolContext, args: S.EscalateToOpsIn) -> S.EscalateToOpsOut:
    """Raises the hand-off. The record is built from DB state, never from free text: ops reads the conversation in the
    console (thread id + driver message ids)."""
    s = ctx.settings
    # A hand-off must never fail over optional extras: facts / options the model added that are not on the allow-list
    # (or are free text) are dropped, so no free text reaches the record and the escalation still happens.
    clean_facts = {k: v for k, v in args.facts.items()
                   if k in s.escalation_fact_keys and not (isinstance(v, str) and not _FACT_VALUE.fullmatch(v))}
    clean_tried = [o for o in args.options_tried if o and _FACT_VALUE.fullmatch(o)][: s.escalation_max_options_tried]
    if len(clean_facts) != len(args.facts) or len(clean_tried) != len(args.options_tried):
        log.info("escalate_to_ops: dropped %d fact(s) / %d option(s) not on the allow-list",
                 len(args.facts) - len(clean_facts), len(args.options_tried) - len(clean_tried))
    args = args.model_copy(update={"facts": clean_facts, "options_tried": clean_tried})
    with ctx.engine.connect() as conn:
        res = C.resolve_shipment(conn, ctx, args.shipment_id)
    ship = res.shipment
    if ship is None and res.outcome in (C.NOT_YOUR_SHIPMENT, C.SHIPMENT_MISMATCH):
        return _unresolved(S.EscalateToOpsOut, res)
    # An unresolvable load (none open, or several and none chosen) may still be escalated, without a shipment.
    with db.transaction(ctx.engine) as conn:
        facts: dict = dict(args.facts)
        facts.update({"thread_id": ctx.thread_id, "driver_message_ids": [ctx.message_id],
                      "recent_tool_results": [
                          {"tool": str(r.get("tool"))[:48], "outcome": str(r.get("outcome"))[:48],
                           "reasons": [str(x)[:48] for x in list(r.get("reasons") or [])[:5]]}
                          for r in ctx.recent_tool_results[-10:]]})
        if ship is not None:
            booking, others = C.current_booking(conn, ship, s)
            eta, risk, _, _ = _eta_and_risk(conn, ctx, ship)
            claims = conn.execute(
                text("SELECT claim_id::text AS claim_id, status, window_start, window_end FROM capacity_claims "
                     "WHERE shipment_id = :s AND run_index = 0 AND status = ANY(:st) ORDER BY created_at"),
                {"s": ship.shipment_id, "st": list(C.ACTIVE_CLAIMS)}).mappings().all()
            facts.update({
                "order_reference": ship.order_reference, "shipment_status": ship.status,
                "booking_snapshot": booking.model_dump(mode="json"),
                "latest_eta": C.eta_view(eta, ship.tz).model_dump(mode="json") if eta else None, "booking_risk": risk,
                "open_claims": [{"claim_id": c["claim_id"], "status": c["status"],
                                 "window_start": c["window_start"].isoformat(), "window_end": c["window_end"].isoformat()}
                                for c in claims]})
        db_trigger = "E10" if args.trigger_code == "AGENT_UNRESOLVED" else args.trigger_code
        detail = args.summary_code if args.trigger_code != "AGENT_UNRESOLVED" else "AGENT_UNRESOLVED:" + args.summary_code
        scope = ship.shipment_id if ship else "DRV-" + ctx.driver_id
        esc = raise_escalation(
            conn, ctx.clock, trigger_code=db_trigger, trigger_detail=detail[:200],
            shipment_id=ship.shipment_id if ship else None, driver_id=ctx.driver_id, thread_id=ctx.thread_id,
            dedupe_key=f"B8:{args.trigger_code}:{scope}",
            handoff={"summary_code": args.summary_code, "facts": facts, "options_tried": list(args.options_tried)})
    return S.EscalateToOpsOut(outcome="ESCALATED", shipment_id=ship.shipment_id if ship else None, escalation_id=esc)
