"""Customer tracking portal (B13): two read-only screens, "Track your order" and "Order journey".

Access is by tracking id only (Q13). The ONLY write is the rate-limit counter. `POST /track` takes the id in the form
body (never in a URL), counts the lookup against the client's rate limit first, resolves the id to one shipment and
renders that one journey in the response: no shipment id in any URL, no redirect. Unknown, malformed, revoked and expired
ids all return the same 404 page (same body, no request id in it). The JSON twin `POST /api/portal/track` returns the same
journey as JSON with the same refusals. Every response is `no-store`.
"""
from __future__ import annotations

from fastapi import APIRouter, Form, Request

from setuhaul.api.deps import clock_of, engine_of, settings_of
from setuhaul.api.deps import client_ip
from setuhaul.portal import tracking
from setuhaul.portal.lookup import lookup
from setuhaul.web.support import render

router = APIRouter(include_in_schema=False)

NOT_FOUND = "We could not find that tracking id. Check it and try again."
TOO_MANY = "Too many lookups. Please wait a minute and try again."
_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"}


def _lookup(request: Request, code: str | None) -> tuple[int, dict | None]:
    return lookup(engine_of(request), clock_of(request), settings_of(request), code, client_ip(request))


def _ctx(request: Request, **extra) -> dict:
    ctx = {"user": None, "csrf": "", "poll": 0, "request_id": "", "flash": None, "active": "", "error": None,
           "journey": None, "tid": "", "refresh_s": settings_of(request).portal_refresh_s}
    ctx.update(extra)
    return ctx


def _page(request: Request, name: str, ctx: dict, status: int = 200):
    resp = render(request, name, ctx, status=status)
    resp.headers.update(_HEADERS)
    return resp


@router.get("/track")
def track_page(request: Request):
    return _page(request, "portal_track.html", _ctx(request))


@router.post("/track")
def track_lookup(request: Request, tracking_id: str = Form("")):
    status, journey = _lookup(request, tracking_id)
    if status == 429:
        return _page(request, "portal_track.html", _ctx(request, error=TOO_MANY), 429)
    if journey is None:
        return _page(request, "portal_track.html", _ctx(request, error=NOT_FOUND), 404)
    tid = tracking.normalize(tracking_id) or ""
    name = "_portal_journey.html" if request.headers.get("hx-request") else "portal_journey.html"
    return _page(request, name, _ctx(request, journey=journey, tid=tid))
