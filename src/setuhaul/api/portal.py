"""Customer tracking lookup (B13, moved here in B16): read-only, scoped to the one shipment the tracking id resolves
to, no session. The id travels in the JSON body only (never in a URL). Unknown, malformed, revoked and expired ids all
get the same 404 (same body); a rate-limited client gets 429 before any hash lookup. The answer is the allow-listed
journey (`portal.read`): never driver, truck, priority, chat, escalations, notes, audit, staff or other orders. Every
response is `no-store`, `no-referrer` and `noindex`. The only writes are the rate-limit counter and one usage row."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from setuhaul.api import schemas as m
from setuhaul.api.deps import client_ip, clock_of, engine_of, settings_of
from setuhaul.portal.lookup import lookup
from setuhaul.portal.tracking import normalize

router = APIRouter(prefix="/portal", tags=["portal"])
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"}


class TrackBody(BaseModel):
    tracking_id: str = ""


@router.post("/track", response_model=m.Journey, responses={
    404: {"model": m.Problem, "description": "NOT_FOUND: the same answer for every bad id"},
    429: {"model": m.Problem, "description": "TOO_MANY_LOOKUPS"}})
def track(body: TrackBody, request: Request, response: Response) -> dict:
    status, journey = lookup(engine_of(request), clock_of(request), settings_of(request), body.tracking_id,
                             client_ip(request))
    if status == 429:
        raise HTTPException(429, "TOO_MANY_LOOKUPS", headers=HEADERS)
    if journey is None:
        raise HTTPException(404, "NOT_FOUND", headers=HEADERS)
    response.headers.update(HEADERS)
    return {"tracking_id": normalize(body.tracking_id), **journey}
