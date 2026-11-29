"""HTML routes of the ops console (B7b): Jinja2 + HTMX, server-rendered. Every route parses a form, calls the SAME
read models (`setuhaul.ops_views`) and command handlers (`setuhaul.api.ops`, which call the services) as the JSON API, and
renders a template. No booking, stage or priority rule is decided here or in a template.

Screens: sign-in, orders and pickups board, approval and booking queue, dock timeline, gate and docks, escalation
queue. Actions return an HTML partial (the refreshed panel plus a flash message). CSRF: hidden `csrf_token` field or the
`X-CSRF-Token` header that HTMX sends from <body>. Pages poll their panel every `console_poll_seconds`.
"""
from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from sqlalchemy import text

from setuhaul import ops_views
from setuhaul.api import ops as api_ops
from setuhaul.api.deps import client_ip, clock_of, engine_of, new_csrf_token, settings_of
from setuhaul.auth import User, revoke_session
from setuhaul.auth.signin import sign_in
from setuhaul.errors import InputError
from setuhaul.facility import service as facility
from setuhaul.ledger import write_audit
from setuhaul.portal import tracking
from setuhaul.web.support import (
    ALL, OPS, STEP_LABEL, check_csrf, flash_from, call, local_time, page_context, parse_local, pick_facility, render,
    require, timeline_view, web_user,
)

router = APIRouter(include_in_schema=False)
RESOLUTIONS = ("RESOLVED", "BOOKED", "SENT_TO_PLANNING", "DRIVER_CONTACTED", "NO_ACTION_NEEDED", "DUPLICATE")


def safe_next(value: str | None) -> str:
    return value if value and value.startswith("/") and not value.startswith("//") and "\\" not in value else "/"


def ops_user(request: Request, user: User = Depends(web_user)) -> User:
    require(user, *OPS)
    return user


def any_user(request: Request, user: User = Depends(web_user)) -> User:
    require(user, *ALL)
    return user


def home_for(user: User) -> str:
    return "/gate" if user.role == "STAFF" else "/board"


# ------------------------------------------------------------------------------------------------ sign in / out

@router.get("/")
def index(user: User = Depends(web_user)):
    return RedirectResponse(home_for(user), status_code=303)


@router.get("/login")
def login_page(request: Request, next: str = "/"):
    return render(request, "login.html", {"next": safe_next(next), "error": None, "request_id": request.state.request_id,
                                          "user": None, "csrf": "", "poll": 0, "flash": None})


@router.post("/login")
def login(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("/")):
    result = sign_in(engine_of(request), clock_of(request), settings_of(request), username, password,
                     client_ip(request))
    if result.user is None:
        error, status = {
            "TOO_MANY_ATTEMPTS": ("Too many failed attempts. Wait a while and try again.", 429),
            "PASSWORD_TOO_LONG": ("That username or password is too long.", 400)}.get(
            result.outcome, ("Wrong username or password.", 401))
        return render(request, "login.html", {"next": safe_next(next), "error": error,
                                              "request_id": request.state.request_id, "user": None, "csrf": "",
                                              "poll": 0, "flash": None}, status=status)
    request.session.clear()
    request.session["sid"] = result.session_id
    request.session["csrf"] = new_csrf_token()
    target = safe_next(next)
    return RedirectResponse(home_for(result.user) if target == "/" else target, status_code=303)


@router.post("/logout")
def logout(request: Request, csrf_token: str = Form(""), user: User = Depends(web_user)):
    check_csrf(request, csrf_token)
    with engine_of(request).begin() as conn:
        revoke_session(conn, clock_of(request), request.session.get("sid"))
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# ------------------------------------------------------------------------------------------------ orders and pickups board

def _board_ctx(request: Request, user: User, facility_id: str, status: str, alert: str, flash=None) -> dict[str, Any]:
    facs = _all_facilities(request, user)
    fac = facility_id if user.role != "STAFF" else user.facility_id
    if user.role == "STAFF" and facility_id and facility_id != user.facility_id:
        raise HTTPException(403, "You can only see your own facility.")
    with engine_of(request).connect() as conn:
        rows = ops_views.orders_board(conn, clock_of(request).now(), settings_of(request), facility_id=fac or None,
                                      status=status or None, alert=alert or None)
    return page_context(request, user, rows=rows, facilities=facs, tz={f["facility_id"]: f["timezone"] for f in facs},
                        f_facility=fac or "", f_status=status, f_alert=alert, flash=flash, active="board",
                        statuses=("PLANNED", "ASSIGNED", "IN_TRANSIT", "AT_GATE", "IN_DOCK", "COMPLETED", "CANCELLED",
                                  "NOT_BOOKED", "REQUESTED", "CONFIRMED"),
                        alerts=("VALID_NOT_BOOKED", "BOOKING_UNFIT", "NOT_AT_GATE", "LONG_YARD_WAIT", "UNLOAD_OVERRUN",
                                "GATE_OUT_MISSING", "DRIVER_REPORT_NOT_RECORDED", "DRIVER_STAFF_TIME_GAP",
                                "PICKUP_OVERDUE"))


def _all_facilities(request: Request, user: User) -> list[dict[str, Any]]:
    from setuhaul.web.support import facilities
    return facilities(request, user)


@router.get("/board")
def board(request: Request, facility_id: str = "", status: str = "", alert: str = "", user: User = Depends(any_user)):
    return render(request, "board.html", _board_ctx(request, user, facility_id, status, alert))


@router.get("/board/rows")
def board_rows(request: Request, facility_id: str = "", status: str = "", alert: str = "",
               user: User = Depends(any_user)):
    return render(request, "_board_rows.html", _board_ctx(request, user, facility_id, status, alert))


@router.post("/board/pickup")
def board_pickup(request: Request, shipment_id: str = Form(...), departure_local: str = Form(""),
                 reported_order_reference: str = Form(""), idem: str = Form(...), csrf_token: str = Form(""),
                 facility_id: str = Form(""), status: str = Form(""), alert: str = Form(""),
                 user: User = Depends(ops_user)):
    check_csrf(request, csrf_token)
    with engine_of(request).connect() as conn:
        tz = conn.execute(text("SELECT f.timezone FROM shipments s JOIN facilities f ON f.facility_id = "
                               "s.destination_facility_id WHERE s.shipment_id = :s"), {"s": shipment_id}).scalar_one_or_none()
    try:
        when = parse_local(departure_local, tz)
        if when is None:
            raise InputError("departure time is required")
        body = api_ops.MarkPickup(shipment_id=shipment_id, departure_ts=when,
                                  reported_order_reference=reported_order_reference.strip() or None)
        status_code, result = call(api_ops.mark_pickup, request, user, body=body, key=idem)
    except (InputError, ValidationError) as exc:
        status_code, result = 422, {"outcome": "INVALID_REQUEST", "reasons": [str(exc)[:120]]}
    flash = flash_from(status_code, result, request)
    return render(request, "_board_rows.html", _board_ctx(request, user, facility_id, status, alert, flash))


# ------------------------------------------------------------------------------------------------ approval queue

def _approvals_ctx(request: Request, user: User, facility_id: str, flash=None) -> dict[str, Any]:
    facs, fac = pick_facility(request, user, facility_id or None) if facility_id else (_all_facilities(request, user), None)
    with engine_of(request).connect() as conn:
        queue = ops_views.approval_queue(conn, clock_of(request).now(), settings_of(request),
                                         facility_id=fac["facility_id"] if fac else None)
    return page_context(request, user, queue=queue, facilities=facs, f_facility=fac["facility_id"] if fac else "",
                        tz={f["facility_id"]: f["timezone"] for f in facs}, flash=flash, active="approvals")


@router.get("/approvals")
def approvals(request: Request, facility_id: str = "", user: User = Depends(ops_user)):
    return render(request, "approvals.html", _approvals_ctx(request, user, facility_id))


@router.get("/approvals/panel")
def approvals_panel(request: Request, facility_id: str = "", user: User = Depends(ops_user)):
    return render(request, "_approvals_panel.html", _approvals_ctx(request, user, facility_id))


def _approval_result(request, user, facility_id, status_code, result):
    return render(request, "_approvals_panel.html",
                  _approvals_ctx(request, user, facility_id, flash_from(status_code, result, request)))


@router.post("/approvals/book")
def approvals_book(request: Request, shipment_id: str = Form(...), start_slot_id: str = Form(...), idem: str = Form(...),
                   csrf_token: str = Form(""), facility_id: str = Form(""), user: User = Depends(ops_user)):
    check_csrf(request, csrf_token)
    code, res = call(api_ops.book_initial, request, user, body=api_ops.BookInitial(shipment_id=shipment_id,
                     start_slot_id=start_slot_id), key=idem)
    return _approval_result(request, user, facility_id, code, res)


@router.post("/approvals/{claim_id}/confirm")
def approvals_confirm(claim_id: str, request: Request, target_start_slot_id: str = Form(""), idem: str = Form(...),
                      csrf_token: str = Form(""), facility_id: str = Form(""), user: User = Depends(ops_user)):
    check_csrf(request, csrf_token)
    code, res = call(api_ops.confirm, request, user, claim_id,
                     body=api_ops.Confirm(target_start_slot_id=target_start_slot_id.strip() or None), key=idem)
    return _approval_result(request, user, facility_id, code, res)


@router.post("/approvals/{claim_id}/reject")
def approvals_reject(claim_id: str, request: Request, reason: str = Form(""), idem: str = Form(...),
                     csrf_token: str = Form(""), facility_id: str = Form(""), user: User = Depends(ops_user)):
    check_csrf(request, csrf_token)
    try:
        body = api_ops.Reject(reason=reason)
    except ValidationError:
        return _approval_result(request, user, facility_id, 422, {"outcome": "INVALID_REQUEST", "reasons": ["a reason is required"]})
    code, res = call(api_ops.reject, request, user, claim_id, body=body, key=idem)
    return _approval_result(request, user, facility_id, code, res)


@router.post("/approvals/{claim_id}/assign")
def approvals_assign(claim_id: str, request: Request, target_start_slot_id: str = Form(""), reason: str = Form(""),
                     mode: str = Form("assign"), idem: str = Form(...), csrf_token: str = Form(""),
                     facility_id: str = Form(""), user: User = Depends(ops_user)):
    check_csrf(request, csrf_token)
    fn = api_ops.reroute if mode == "reroute" else api_ops.assign_dock
    try:
        body = api_ops.AssignDock(target_start_slot_id=target_start_slot_id.strip(), reason=reason)
    except ValidationError:
        return _approval_result(request, user, facility_id, 422, {"outcome": "INVALID_REQUEST", "reasons": ["a reason is required"]})
    code, res = call(fn, request, user, claim_id, body=body, key=idem)
    return _approval_result(request, user, facility_id, code, res)


# ------------------------------------------------------------------------------------------------ dock timeline

def _timeline_ctx(request: Request, user: User, facility_id: str, day: str, flash=None) -> dict[str, Any]:
    facs, fac = pick_facility(request, user, facility_id or None)
    clock = clock_of(request)
    with engine_of(request).connect() as conn:
        tz = fac["timezone"]
        try:
            the_day = date.fromisoformat(day) if day else clock.now().astimezone(__import__("zoneinfo").ZoneInfo(tz)).date()
        except ValueError:
            raise HTTPException(422, "Bad date.")
        tl = ops_views.dock_timeline(conn, fac["facility_id"], the_day, clock.now(), settings_of(request))
    return page_context(request, user, tl=timeline_view(tl), facilities=facs, fac=fac, day=the_day.isoformat(), tz=fac["timezone"],
                        flash=flash, active="timeline")


@router.get("/timeline")
def timeline(request: Request, facility_id: str = "", day: str = "", user: User = Depends(ops_user)):
    return render(request, "timeline.html", _timeline_ctx(request, user, facility_id, day))


@router.get("/timeline/panel")
def timeline_panel(request: Request, facility_id: str = "", day: str = "", user: User = Depends(ops_user)):
    return render(request, "_timeline_panel.html", _timeline_ctx(request, user, facility_id, day))


@router.post("/timeline/move")
def timeline_move(request: Request, priority_shipment_id: str = Form(...), moved_claim_id: str = Form(...),
                  alternative_slot_id: str = Form(""), reason: str = Form(""), idem: str = Form(...),
                  csrf_token: str = Form(""), facility_id: str = Form(""), day: str = Form(""),
                  user: User = Depends(ops_user)):
    check_csrf(request, csrf_token)
    body = api_ops.PriorityReschedule(priority_shipment_id=priority_shipment_id, moved_claim_id=moved_claim_id,
                                      alternative_slot_id=alternative_slot_id.strip() or None,
                                      reason=reason.strip() or None)
    code, res = call(api_ops.reschedule, request, user, body=body, key=idem)
    return render(request, "_timeline_panel.html",
                  _timeline_ctx(request, user, facility_id, day, flash_from(code, res, request)))


# ------------------------------------------------------------------------------------------------ gate and docks

def _gate_ctx(request: Request, user: User, facility_id: str, flash=None, clear_detail: bool = False) -> dict[str, Any]:
    facs, fac = pick_facility(request, user, facility_id or None)
    with engine_of(request).connect() as conn:
        g = ops_views.gate_and_docks(conn, fac["facility_id"], clock_of(request).now(), settings_of(request))
    return page_context(request, user, g=g, facilities=facs, fac=fac, tz=fac["timezone"], flash=flash,
                        clear_detail=clear_detail, active="gate", columns=(
                            ("expected", "Expected"), ("in_yard", "In yard"), ("at_dock", "At dock"),
                            ("leaving", "Leaving")))


@router.get("/gate")
def gate(request: Request, facility_id: str = "", user: User = Depends(any_user)):
    return render(request, "gate.html", _gate_ctx(request, user, facility_id))


@router.get("/gate/board")
def gate_board(request: Request, facility_id: str = "", user: User = Depends(any_user)):
    return render(request, "_gate_board.html", _gate_ctx(request, user, facility_id))


@router.post("/gate/step")
def gate_step(request: Request, shipment_id: str = Form(...), step: str = Form(...), facility_id: str = Form(""),
              dock_id: str = Form(""), dock_reason: str = Form(""), event_local: str = Form(""),
              late_reason: str = Form(""), idem: str = Form(...), csrf_token: str = Form(""),
              user: User = Depends(any_user)):
    check_csrf(request, csrf_token)
    _, fac = pick_facility(request, user, facility_id or None)
    try:
        body = api_ops.FacilityStep(
            shipment_id=shipment_id, step=step, facility_id=fac["facility_id"], dock_id=dock_id.strip() or None,
            dock_reason=dock_reason.strip() or None, late_reason=late_reason.strip() or None,
            event_ts=parse_local(event_local, fac["timezone"]))
        code, res = call(api_ops.facility_step, request, user, body=body, key=idem)
    except (InputError, ValidationError) as exc:
        code, res = 422, {"outcome": "INVALID_REQUEST", "reasons": [str(exc)[:120]]}
    return render(request, "_gate_board.html",
                  _gate_ctx(request, user, fac["facility_id"], flash_from(code, res, request), clear_detail=True))


@router.post("/gate/undo")
def gate_undo(request: Request, shipment_id: str = Form(...), facility_id: str = Form(""), idem: str = Form(...),
              csrf_token: str = Form(""), user: User = Depends(any_user)):
    check_csrf(request, csrf_token)
    _, fac = pick_facility(request, user, facility_id or None)
    code, res = call(api_ops.facility_undo, request, user, body=api_ops.UndoStep(shipment_id=shipment_id), key=idem)
    return render(request, "_gate_board.html",
                  _gate_ctx(request, user, fac["facility_id"], flash_from(code, res, request), clear_detail=True))


@router.post("/gate/unexpected")
def gate_unexpected(request: Request, facility_id: str = Form(""), shipment_id: str = Form(""),
                    truck_registration: str = Form(""), order_reference: str = Form(""), carrier_name: str = Form(""),
                    driver_name: str = Form(""), idem: str = Form(...), csrf_token: str = Form(""),
                    user: User = Depends(any_user)):
    check_csrf(request, csrf_token)
    _, fac = pick_facility(request, user, facility_id or None)
    details = {k: v.strip() for k, v in (("truck_registration", truck_registration), ("order_reference", order_reference),
                                         ("carrier_name", carrier_name), ("driver_name", driver_name)) if v.strip()}
    body = api_ops.UnexpectedTruck(facility_id=fac["facility_id"], shipment_id=shipment_id.strip() or None,
                                   details=details)
    code, res = call(api_ops.unexpected_truck, request, user, body=body, key=idem)
    return render(request, "_gate_board.html",
                  _gate_ctx(request, user, fac["facility_id"], flash_from(code, res, request), clear_detail=True))


@router.get("/gate/find")
def gate_find(request: Request, q: str = "", facility_id: str = "", user: User = Depends(any_user)):
    _, fac = pick_facility(request, user, facility_id or None)
    with engine_of(request).connect() as conn:
        found = facility.find_truck(conn, q, facility_id=fac["facility_id"])
    return render(request, "_gate_find.html", page_context(request, user, found=found, fac=fac, q=q))


@router.get("/gate/card/{shipment_id}")
def gate_card(shipment_id: str, request: Request, facility_id: str = "", user: User = Depends(any_user)):
    """Card detail: history, staff vs driver times, the next step, undo, late entry and other-dock forms."""
    facs, fac = pick_facility(request, user, facility_id or None)
    with engine_of(request).connect() as conn:
        g = ops_views.gate_and_docks(conn, fac["facility_id"], clock_of(request).now(), settings_of(request))
        docks = [dict(r) for r in conn.execute(
            text("SELECT dock_id, dock_code FROM docks WHERE facility_id = :f AND dock_status = 'ACTIVE' ORDER BY dock_code"),
            {"f": fac["facility_id"]}).mappings().all()]
        card = next((c for col in ("expected", "in_yard", "at_dock", "leaving") for c in g[col]
                     if c["shipment_id"] == shipment_id), None)
        if card is None:  # a truck found by search that has no card yet
            row = facility.find_truck(conn, shipment_id, facility_id=fac["facility_id"])
            row = next((r for r in row if r["shipment_id"] == shipment_id), None)
            if row is None:
                raise HTTPException(404, "Truck not found at this facility.")
            card = {**row, "next_step": "GATE_IN", "times": [], "history": [], "undo_available": False,
                    "booked_dock_code": None, "claim_status": None, "facility_id": fac["facility_id"],
                    "truck_registration": row["registration_number"], "uncarded": True}
    return render(request, "_gate_detail.html", page_context(request, user, card=card, docks=docks, fac=fac,
                                                             tz=fac["timezone"]))


# ------------------------------------------------------------------------------------------------ escalation queue

def _threads_for(request: Request, queue) -> dict[str, dict[str, Any]]:
    """escalation_id -> its chat thread with the takeover flag and the last messages (shared read model)."""
    if not queue:
        return {}
    with engine_of(request).connect() as conn:
        return ops_views.escalation_threads(conn, queue)


def _esc_ctx(request: Request, user: User, facility_id: str, trigger: str, flash=None) -> dict[str, Any]:
    facs = _all_facilities(request, user)
    with engine_of(request).connect() as conn:
        queue = ops_views.escalation_queue(conn, clock_of(request).now(), facility_id=facility_id or None,
                                           trigger_code=trigger or None)
    return page_context(request, user, queue=queue, facilities=facs, f_facility=facility_id, f_trigger=trigger,
                        threads=_threads_for(request, queue),
                        triggers=[f"E{i}" for i in range(1, 12)], resolutions=RESOLUTIONS, flash=flash,
                        tz={f["facility_id"]: f["timezone"] for f in facs}, active="escalations")


@router.get("/escalations")
def escalations(request: Request, facility_id: str = "", trigger: str = "", user: User = Depends(ops_user)):
    return render(request, "escalations.html", _esc_ctx(request, user, facility_id, trigger))


@router.get("/escalations/panel")
def escalations_panel(request: Request, facility_id: str = "", trigger: str = "", user: User = Depends(ops_user)):
    return render(request, "_escalations_panel.html", _esc_ctx(request, user, facility_id, trigger))


@router.post("/escalations/{escalation_id}/take")
def escalations_take(escalation_id: str, request: Request, idem: str = Form(...), csrf_token: str = Form(""),
                     facility_id: str = Form(""), trigger: str = Form(""), user: User = Depends(ops_user)):
    check_csrf(request, csrf_token)
    code, res = call(api_ops.take_escalation, request, user, escalation_id, key=idem)
    return render(request, "_escalations_panel.html",
                  _esc_ctx(request, user, facility_id, trigger, flash_from(code, res, request)))


@router.post("/escalations/{escalation_id}/resolve")
def escalations_resolve(escalation_id: str, request: Request, resolution_code: str = Form(""), note: str = Form(""),
                        idem: str = Form(...), csrf_token: str = Form(""), facility_id: str = Form(""),
                        trigger: str = Form(""), user: User = Depends(ops_user)):
    check_csrf(request, csrf_token)
    code, res = call(api_ops.resolve_escalation, request, user, escalation_id,
                     body=api_ops.Resolve(resolution_code=resolution_code, note=note.strip() or None), key=idem)
    return render(request, "_escalations_panel.html",
                  _esc_ctx(request, user, facility_id, trigger, flash_from(code, res, request)))


# ------------------------------------------------------------------------------------------------ takeover (B10)

def _thread_panel(request: Request, user: User, facility_id: str, trigger: str, op, thread_id: str, idem: str,
                  **kwargs):
    code, res = call(op, request, user, thread_id, key=idem, **kwargs)
    return render(request, "_escalations_panel.html",
                  _esc_ctx(request, user, facility_id, trigger, flash_from(code, res, request)))


@router.post("/threads/{thread_id}/takeover")
def thread_takeover(thread_id: str, request: Request, idem: str = Form(...), csrf_token: str = Form(""),
                    facility_id: str = Form(""), trigger: str = Form(""), user: User = Depends(ops_user)):
    check_csrf(request, csrf_token)
    return _thread_panel(request, user, facility_id, trigger, api_ops.take_over_thread, thread_id, idem)


@router.post("/threads/{thread_id}/release")
def thread_release(thread_id: str, request: Request, idem: str = Form(...), csrf_token: str = Form(""),
                   facility_id: str = Form(""), trigger: str = Form(""), user: User = Depends(ops_user)):
    check_csrf(request, csrf_token)
    return _thread_panel(request, user, facility_id, trigger, api_ops.release_thread, thread_id, idem)


@router.post("/threads/{thread_id}/message")
def thread_message(thread_id: str, request: Request, message: str = Form(""), idem: str = Form(...),
                   csrf_token: str = Form(""), facility_id: str = Form(""), trigger: str = Form(""),
                   user: User = Depends(ops_user)):
    check_csrf(request, csrf_token)
    return _thread_panel(request, user, facility_id, trigger, api_ops.ops_send_message, thread_id, idem,
                         body=api_ops.OpsMessage(message=message))


# ------------------------------------------------------------------------------------------------ shipment page, handover code (B10)

def _shipment_ctx(request: Request, user: User, shipment_id: str, flash=None, new_code: str | None = None,
                  new_tracking: str | None = None) -> dict[str, Any]:
    with engine_of(request).connect() as conn:
        ship = conn.execute(text(
            "SELECT s.shipment_id, s.order_reference, s.customer_name, s.current_status, s.priority_code, d.driver_name, "
            "v.registration_number, f.facility_name, f.timezone FROM shipments s "
            "LEFT JOIN drivers d ON d.driver_id = s.driver_id LEFT JOIN vehicles v ON v.vehicle_id = s.vehicle_id "
            "LEFT JOIN facilities f ON f.facility_id = s.destination_facility_id WHERE s.shipment_id = :s"),
            {"s": shipment_id}).mappings().first()
        if ship is None:
            raise HTTPException(404, "Unknown shipment.")
        active = conn.execute(text(
            "SELECT issued_at, failed_attempts FROM shipment_access_codes WHERE shipment_id = :s AND revoked_at IS NULL"),
            {"s": shipment_id}).mappings().first()
        trk = tracking.active_info(conn, shipment_id)
        trk_ends = tracking.expires_at(conn, shipment_id, settings_of(request)) if trk else None
    return page_context(request, user, ship=dict(ship), code_row=dict(active) if active else None, new_code=new_code,
                        tracking_row=trk, tracking_ends=trk_ends, new_tracking=new_tracking, flash=flash, active="board")


@router.get("/shipments/{shipment_id}")
def shipment_page(shipment_id: str, request: Request, user: User = Depends(ops_user)):
    return render(request, "shipment.html", _shipment_ctx(request, user, shipment_id))


@router.post("/shipments/{shipment_id}/handover-code")
def shipment_handover_code(shipment_id: str, request: Request, idem: str = Form(...), csrf_token: str = Form(""),
                           user: User = Depends(ops_user)):
    """The code is rendered in this response only (it is stored hashed); reload the page and it is gone."""
    check_csrf(request, csrf_token)
    code, res = call(api_ops.generate_handover_code, request, user, shipment_id, key=idem)
    new_code = (res.get("detail") or {}).get("code") if code < 400 else None
    flash = flash_from(code, res, request)
    if new_code:
        flash["text"] = "Handover code generated. Show it to the driver now: it cannot be shown again."
    elif code < 400:
        flash["text"] = "This request was already processed. Generate a new code if the driver needs one."
    resp = render(request, "_handover_panel.html", _shipment_ctx(request, user, shipment_id, flash, new_code))
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ------------------------------------------------------------------------------------------------ tracking id (B13)

@router.post("/shipments/{shipment_id}/tracking-id")
def shipment_tracking_id(shipment_id: str, request: Request, csrf_token: str = Form(""), user: User = Depends(ops_user)):
    """Issue the shipment's one tracking id (409 when one was ever issued; there is no regenerate). Rendered in this
    response only on this legacy page."""
    check_csrf(request, csrf_token)
    new_id = None
    try:
        with engine_of(request).begin() as conn:
            new_id = tracking.issue(conn, shipment_id, str(user.user_id), clock_of(request), settings_of(request))
            write_audit(conn, clock_of(request), action="TRACKING_ID_GENERATED", entity_type="shipment",
                        entity_id=shipment_id, shipment_id=shipment_id, actor_type="OPS", actor_ref=str(user.user_id))
    except LookupError:
        raise HTTPException(404, "Unknown shipment.") from None
    except ValueError:
        raise HTTPException(409, "A tracking id was already issued for this shipment") from None
    flash = {"ok": True, "text": "Tracking id generated. Give it to the customer now: it cannot be shown again.",
             "detail": "", "outcome": "OK", "request_id": getattr(request.state, "request_id", "")}
    resp = render(request, "_tracking_panel.html", _shipment_ctx(request, user, shipment_id, flash, new_tracking=new_id))
    resp.headers["Cache-Control"] = "no-store"
    return resp
