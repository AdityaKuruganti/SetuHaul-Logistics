"""Helpers for the HTML console: users / roles / CSRF for HTML routes, facility-local time, flash messages and the
timeline geometry. Presentation only: no booking, stage or priority rule lives here (those stay in the services the
routes call)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Request, Response
from pydantic import ValidationError
from sqlalchemy import text
from starlette.templating import Jinja2Templates

from setuhaul.api.deps import clock_of, engine_of, safe_equal, session_user_of, settings_of
from setuhaul.api.middleware import note_role
from setuhaul.auth import User
from setuhaul.errors import InputError

WEB_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))  # autoescape is on for .html
DEFAULT_TZ = "Asia/Kolkata"


# ------------------------------------------------------------------------------------------------ time

def _zone(tz: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(tz or DEFAULT_TZ)
    except Exception:  # noqa: BLE001
        return ZoneInfo(DEFAULT_TZ)


def local_time(value: datetime | None, tz: str | None = None) -> str:
    return "" if value is None else value.astimezone(_zone(tz)).strftime("%H:%M")


def local_datetime(value: datetime | None, tz: str | None = None) -> str:
    return "" if value is None else value.astimezone(_zone(tz)).strftime("%d %b %H:%M")


def minutes(value: float | None) -> str:
    """68.0 -> '1:08'."""
    if value is None:
        return ""
    total = int(round(value))
    return f"{total // 60}:{total % 60:02d}"


def parse_local(value: str | None, tz: str | None) -> datetime | None:
    """A browser `datetime-local` value ('2026-08-10T09:05') read as facility-local time."""
    if not value or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        raise InputError("That date and time is not valid.") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_zone(tz))


templates.env.filters["lt"] = local_time
templates.env.filters["ldt"] = local_datetime
templates.env.filters["hm"] = minutes


# ------------------------------------------------------------------------------------------------ auth for HTML

class WebRedirect(Exception):
    def __init__(self, url: str):
        self.url = url


def web_user(request: Request) -> User:
    """Signed-in active user (server-side session not revoked / expired), else redirect to the sign-in page
    (HTMX gets an HX-Redirect)."""
    user = session_user_of(request)
    if user is None:
        request.session.clear()
        nxt = quote(request.url.path) if request.method == "GET" else ""
        raise WebRedirect("/login" + (f"?next={nxt}" if nxt and nxt != "/" else ""))
    note_role(request.scope, user.role)
    request.state.user = user
    return user


def check_csrf(request: Request, form_token: str | None) -> None:
    """Forms carry the session token in a hidden field; HTMX sends it in `X-CSRF-Token` (set on <body>)."""
    expected = request.session.get("csrf", "")
    sent = request.headers.get("x-csrf-token") or form_token or ""
    if not expected or not safe_equal(sent, expected):
        raise HTTPException(403, "CSRF check failed. Reload the page and try again.")


def require(user: User, *roles: str) -> None:
    if user.role not in roles:
        raise HTTPException(403, "Your role cannot open this screen.")


OPS = ("OPS", "OPS_LEAD")
ALL = ("OPS", "OPS_LEAD", "STAFF")


# ------------------------------------------------------------------------------------------------ facilities

def facilities(request: Request, user: User) -> list[dict[str, Any]]:
    with engine_of(request).connect() as conn:
        rows = [dict(r) for r in conn.execute(text(
            "SELECT facility_id, facility_name, timezone FROM facilities WHERE active_flag ORDER BY facility_name"
        )).mappings().all()]
    return [r for r in rows if r["facility_id"] == user.facility_id] if user.role == "STAFF" else rows


def pick_facility(request: Request, user: User, wanted: str | None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """(selectable facilities, the chosen one). STAFF always get their own facility."""
    facs = facilities(request, user)
    if not facs:
        raise HTTPException(404, "No facility is configured for this account.")
    chosen = next((f for f in facs if f["facility_id"] == wanted), None)
    if wanted and chosen is None:
        raise HTTPException(403 if user.role == "STAFF" else 404, "Unknown or not permitted facility.")
    return facs, chosen or facs[0]


# ------------------------------------------------------------------------------------------------ rendering

def new_idem() -> str:
    return uuid.uuid4().hex


def page_context(request: Request, user: User, **extra: Any) -> dict[str, Any]:
    ctx = {
        "user": user, "csrf": request.session.get("csrf", ""), "poll": settings_of(request).console_poll_seconds,
        "request_id": getattr(request.state, "request_id", ""), "idem": new_idem,
        "now": clock_of(request).now(), "flash": None,
    }
    ctx.update(extra)
    return ctx


def render(request: Request, name: str, ctx: dict[str, Any], status: int = 200):
    return templates.TemplateResponse(request, name, ctx, status_code=status)


# ------------------------------------------------------------------------------------------------ results -> flash

from setuhaul.api.present import MESSAGES  # noqa: E402  (moved to a pure module in B16)
SUCCESS_OUTCOMES = {"CONFIRMED", "REJECTED", "RESCHEDULED", "RECORDED", "UNDONE", "OK", "UNEXPECTED_TRUCK"}


def flash_from(status: int, body: dict[str, Any], request: Request) -> dict[str, Any]:
    outcome = body.get("outcome", "ERROR")
    ok = status < 400 and outcome in SUCCESS_OUTCOMES
    detail = ", ".join(str(r) for r in (body.get("reasons") or []) if r != outcome)
    text_ = MESSAGES.get(outcome, outcome.replace("_", " ").capitalize())
    if outcome == "OK" and body.get("detail", {}).get("pickup_outcome") not in (None, "ACCEPTED", "CORROBORATED"):
        ok, text_ = False, f"Pickup recorded with a conflict ({body['detail']['pickup_outcome']}); see the escalation queue."
    return {"ok": ok, "text": text_, "detail": detail, "outcome": outcome,
            "request_id": getattr(request.state, "request_id", "")}


def call(fn: Callable[..., dict], request: Request, user: User, *args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
    """Run one of the JSON command handlers (the same function the API uses, so no logic is duplicated) and return
    (status, body). Service ValueErrors and HTTP errors become a typed body."""
    response = Response()
    try:
        body = fn(*args, request=request, response=response, user=user, **kwargs)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"outcome": "ERROR", "reasons": [str(exc.detail)]}
        return exc.status_code, detail
    except (InputError, ValidationError) as exc:  # bad input only; any other error is a bug (500)
        return 422, {"outcome": "INVALID_REQUEST", "reasons": [str(exc).splitlines()[0][:160]]}
    return response.status_code, body


# ------------------------------------------------------------------------------------------------ timeline geometry

def timeline_view(tl: dict[str, Any]) -> dict[str, Any]:
    """Add percent geometry (left / width) for slots and bars on a shared time axis, hour ruler ticks, and the
    BOOKING_UNFIT flag per bar. Pure layout maths on the read model's output."""
    starts = [s["start"] for d in tl["docks"] for s in d["slots"]]
    ends = [s["end"] for d in tl["docks"] for s in d["slots"]]
    if not starts:
        return {**tl, "ticks": [], "axis_start": tl["day_start"], "axis_end": tl["day_end"]}
    zone = _zone(tl["timezone"])
    t0 = min(starts).astimezone(zone).replace(minute=0, second=0, microsecond=0).astimezone(tl["day_start"].tzinfo)
    last = max(ends).astimezone(zone)
    t1 = (last + timedelta(minutes=59)).replace(minute=0, second=0, microsecond=0).astimezone(tl["day_start"].tzinfo)
    span = (t1 - t0).total_seconds()

    def pos(a: datetime, b: datetime) -> dict[str, float]:
        return {"left": round((a - t0).total_seconds() / span * 100, 3),
                "width": round((b - a).total_seconds() / span * 100, 3)}

    unfit = {a["shipment_id"] for a in tl.get("unfit_alerts", []) if a.get("shipment_id")}
    for d in tl["docks"]:
        for s in d["slots"]:
            s["pos"] = pos(s["start"], s["end"])
        for b in d["bars"]:
            b["pos"] = pos(b["start"], b["end"])
            b["unfit"] = b["shipment_id"] in unfit
    ticks, t = [], t0
    while t < t1:
        ticks.append({"label": local_time(t, tl["timezone"]), "left": round((t - t0).total_seconds() / span * 100, 3)})
        t += timedelta(hours=1)
    return {**tl, "ticks": ticks, "axis_start": t0, "axis_end": t1}


STEP_LABEL = {"GATE_IN": "Gate in", "SEND_TO_DOCK": "Send to dock", "DOCK_IN": "Dock in", "UNLOAD_START": "Start unload",
              "UNLOAD_END": "Unload done", "GATE_OUT": "Gate out"}
templates.env.globals["STEP_LABEL"] = STEP_LABEL
