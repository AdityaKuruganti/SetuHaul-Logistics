"""Driver app JSON API (B10, under /api/v1/driver) and the helpers the HTML driver routes share.

Sign-in: handover code + truck number (auth/handover.py) -> a `portal_sessions` row; the signed cookie holds only its id
(key `driver_sid`, separate from the ops console's `sid`) plus a CSRF token (`driver_csrf`). The driver and the
shipment of every request come from that row, never from the request. A thread of another driver or shipment is 403.
"""
from __future__ import annotations

import threading

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from setuhaul.api import schemas as m
from setuhaul.api.deps import (  # noqa: F401 (client_ip is re-exported for the legacy pages)
    DRIVER_CSRF_COOKIE, clear_csrf_cookie, client_ip, clock_of, engine_of, new_csrf_token, safe_equal,
    set_csrf_cookie, settings_of,
)
from setuhaul.api.middleware import note_role, note_shipment
from setuhaul.auth import handover
from setuhaul.auth.handover import DriverSession
from setuhaul.channel import submit
from setuhaul.channel import view as chat_view

router = APIRouter(prefix="/driver", tags=["driver"])
ERRORS = {401: {"model": m.Problem, "description": "Not signed in"},
          403: {"model": m.Problem, "description": "CSRF, Origin or not your thread"}}
SAFE = frozenset({"GET", "HEAD", "OPTIONS"})
_build_lock = threading.Lock()


# ------------------------------------------------------------------------------------------------ shared helpers

def driver_session_of(request: Request) -> DriverSession | None:
    sid = request.session.get("driver_sid")
    if not sid:
        return None
    with engine_of(request).connect() as conn:
        return handover.driver_session(conn, clock_of(request), settings_of(request), sid)


def tag_request(request: Request, ds: DriverSession) -> None:
    note_role(request.scope, "DRIVER")
    note_shipment(request.scope, ds.shipment_id)  # the verified shipment is the trace id
    request.state.driver_shipment_id = ds.shipment_id


def check_driver_csrf(request: Request, form_token: str | None = None) -> None:
    if request.scope.get("bearer_auth"):  # Authorization: Bearer caller: no ambient cookie, so no CSRF
        return
    expected = request.session.get("driver_csrf", "")
    sent = request.headers.get("x-csrf-token") or form_token or ""
    if not expected or not safe_equal(sent, expected):
        raise HTTPException(403, {"outcome": "CSRF_FAILED"})


def current_driver(request: Request) -> DriverSession:
    ds = driver_session_of(request)
    if ds is None:
        request.session.pop("driver_sid", None)
        raise HTTPException(401, {"outcome": "UNAUTHENTICATED"})
    tag_request(request, ds)
    if request.method not in SAFE:
        check_driver_csrf(request)
    return ds


def start_session(request: Request, ds: DriverSession) -> str:
    """Put the new session in the cookie (the ops keys are left alone). Returns the CSRF token."""
    request.session["driver_sid"] = ds.session_id
    request.session["driver_csrf"] = new_csrf_token()
    return request.session["driver_csrf"]


def end_session(request: Request) -> None:
    with engine_of(request).begin() as conn:
        handover.revoke_portal_session(conn, clock_of(request), request.session.get("driver_sid"))
    request.session.pop("driver_sid", None)
    request.session.pop("driver_csrf", None)


def chat_runner(request: Request):
    """The graph runner (`run(**kw) -> TurnResult`). Tests put a ready one in `app.state.chat_run`; otherwise it is built
    once from settings (real model, Postgres checkpointer) and tracing is switched on for the process."""
    app = request.app
    run = getattr(app.state, "chat_run", None)
    if run is not None:
        return run
    with _build_lock:
        run = getattr(app.state, "chat_run", None)
        if run is None:
            from setuhaul.agent import Deps, build_runner, make_checkpointer
            from setuhaul.llm.factory import build_model
            settings = settings_of(request)
            if not getattr(app.state, "tracing_enabled", False):
                from setuhaul.traces.setup import enable_tracing
                enable_tracing(app.state.engine, settings)
                app.state.tracing_enabled = True
            saver, pool = make_checkpointer(app.state.engine)
            app.state.chat_pool = pool
            _, run = build_runner(Deps(app.state.engine, app.state.clock, settings, build_model(settings)), saver)
            app.state.chat_run = run
    return run


def send(request: Request, ds: DriverSession, client_message_id: str, text: str):
    return submit(engine_of(request), clock_of(request), settings_of(request), chat_runner(request),
                  driver_id=ds.driver_id, client_message_id=client_message_id, text=text, shipment_id=ds.shipment_id,
                  request_id=getattr(request.state, "request_id", None))


# ------------------------------------------------------------------------------------------------ JSON endpoints

class SignInBody(BaseModel):
    code: str = Field(max_length=32)
    truck: str = Field(max_length=64)


class MessageBody(BaseModel):
    client_message_id: str = Field(max_length=64)
    text: str


@router.post("/signin", response_model=m.DriverSignedIn, response_model_exclude_none=True, responses={
    401: {"model": m.DriverSignedIn, "description": "outcome INVALID_CREDENTIALS"},
    429: {"model": m.DriverSignedIn, "description": "outcome TOO_MANY_ATTEMPTS"}})
def signin(body: SignInBody, request: Request, response: Response) -> dict:
    """Handover code + truck number. Sets the HttpOnly session cookie and the `setuhaul_driver_csrf` cookie; the body
    repeats the CSRF token. Wrong code and wrong truck are indistinguishable (401); too many attempts is 429."""
    res = handover.sign_in(engine_of(request), clock_of(request), settings_of(request), code=body.code, truck=body.truck,
                           client_ip=client_ip(request))
    if res.outcome == handover.LOCKED:
        response.status_code = 429
        return {"outcome": "TOO_MANY_ATTEMPTS"}
    if res.session is None:
        response.status_code = 401
        return {"outcome": "INVALID_CREDENTIALS"}
    tag_request(request, res.session)
    csrf = start_session(request, res.session)
    set_csrf_cookie(request, response, DRIVER_CSRF_COOKIE, csrf)
    response.headers["Cache-Control"] = "no-store"
    return {"outcome": "OK", "csrf_token": csrf, "shipment_id": res.session.shipment_id}


@router.post("/signout", response_model=m.SimpleOutcome, responses=ERRORS)
def signout(request: Request, response: Response, ds: DriverSession = Depends(current_driver)) -> dict:
    end_session(request)
    clear_csrf_cookie(response, DRIVER_CSRF_COOKIE)
    return {"outcome": "OK"}


@router.get("/me", response_model=m.DriverMe, responses=ERRORS)
def me(request: Request, response: Response, ds: DriverSession = Depends(current_driver)) -> dict:
    """The signed-in driver's shipment; refreshes the CSRF cookie from the session. 401 when not signed in."""
    csrf = request.session.get("driver_csrf", "")
    if csrf:
        set_csrf_cookie(request, response, DRIVER_CSRF_COOKIE, csrf)
    response.headers["Cache-Control"] = "no-store"
    return {"shipment_id": ds.shipment_id, "csrf_token": csrf}


@router.post("/messages", response_model=m.DriverMessageResult, responses=ERRORS)
def post_message(body: MessageBody, request: Request, response: Response,
                 ds: DriverSession = Depends(current_driver)) -> dict:
    res = send(request, ds, body.client_message_id, body.text)
    response.status_code = res.http_status
    return {"outcome": res.status, "reply": res.reply, "graph_outcome": res.outcome, "message_id": res.message_id,
            "thread_id": res.thread_id, "detail": res.detail}


def _msg(x: dict) -> dict:
    return {"id": x["id"], "sender": x["sender"], "who": x["who"], "mine": x["mine"], "text": x["text"], "ts": x["ts"]}


@router.get("/chat", response_model=m.DriverChat, responses=ERRORS)
def get_chat(request: Request, response: Response, ds: DriverSession = Depends(current_driver)) -> dict:
    """The driver's own conversation, booking card, quick actions and the Option buttons. Read from the database for
    the verified session; showing it reserves and confirms nothing."""
    response.headers["Cache-Control"] = "no-store"
    with engine_of(request).connect() as conn:
        v = chat_view.chat_view(conn, clock_of(request), settings_of(request), ds)
    return {"thread_id": v.thread_id, "takeover": v.takeover, "messages": [_msg(x) for x in v.messages],
            "card": v.card.__dict__ if v.card else None, "actions": [a.__dict__ for a in v.actions],
            "option_buttons": [a.__dict__ for a in v.option_buttons]}


@router.get("/threads/{thread_id}/messages", response_model=m.ThreadMessages, responses=ERRORS)
def thread_messages(thread_id: str, request: Request, response: Response,
                    ds: DriverSession = Depends(current_driver)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    with engine_of(request).connect() as conn:
        if not chat_view.thread_owned(conn, ds, thread_id):
            raise HTTPException(403, {"outcome": "FORBIDDEN"})
        msgs = chat_view.messages(conn, thread_id, fixed=chat_view.fixed_replies(settings_of(request)))
    return {"thread_id": thread_id, "messages": [_msg(x) for x in msgs]}
