"""HTML driver app (B10): sign-in with handover code + truck number, then one chat screen: booking card, messages,
quick actions and a message box. Server-rendered Jinja + HTMX, phone-width layout. The panel polls every
`driver_poll_seconds`. Same session, CSRF and intake functions as the JSON API (api/driver.py)."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from setuhaul.api import driver as api
from setuhaul.api.deps import clock_of, engine_of, settings_of
from setuhaul.auth import handover
from setuhaul.auth.handover import DriverSession
from setuhaul.channel import view as chat_view
from setuhaul.web.support import WebRedirect, render

router = APIRouter(prefix="/driver", include_in_schema=False)

REFUSALS = {
    "RATE_LIMITED": "You are sending messages too fast. Please wait a minute and try again.",
    "TOO_LONG": "That message is too long. Please send it in a few short lines.",
    "INVALID": "Please type a message first.",
    "BUSY": None,  # uses settings.driver_reply_busy
    "FAILED": None,  # uses settings.driver_reply_failed
}


def web_driver(request: Request) -> DriverSession:
    ds = api.driver_session_of(request)
    if ds is None:
        request.session.pop("driver_sid", None)
        raise WebRedirect("/driver/login")
    api.tag_request(request, ds)
    return ds


def _ctx(request: Request, **extra) -> dict:
    s = settings_of(request)
    ctx = {"user": None, "csrf": request.session.get("driver_csrf", ""), "poll": s.driver_poll_seconds,
           "request_id": getattr(request.state, "request_id", ""), "flash": None, "active": "",
           "max_chars": s.max_driver_message_chars, "new_id": lambda: uuid.uuid4().hex}
    ctx.update(extra)
    return ctx


def _panel_ctx(request: Request, ds: DriverSession, **extra) -> dict:
    with engine_of(request).connect() as conn:
        view = chat_view.chat_view(conn, clock_of(request), settings_of(request), ds)
    return _ctx(request, view=view, **extra)


@router.get("/login")
def login_page(request: Request):
    return render(request, "driver_login.html", _ctx(request, error=None))


@router.post("/login")
def login(request: Request, code: str = Form(""), truck: str = Form("")):
    res = handover.sign_in(engine_of(request), clock_of(request), settings_of(request), code=code, truck=truck,
                           client_ip=api.client_ip(request))
    if res.session is None:
        locked = res.outcome == handover.LOCKED
        msg = ("Too many wrong attempts. Please wait a while and try again, or ask your dispatcher."
               if locked else "That code and truck number do not match. Check them and try again.")
        return render(request, "driver_login.html", _ctx(request, error=msg), status=429 if locked else 401)
    api.start_session(request, res.session)
    return RedirectResponse("/driver", status_code=303)


@router.post("/logout")
def logout(request: Request, csrf_token: str = Form(""), ds: DriverSession = Depends(web_driver)):
    api.check_driver_csrf(request, csrf_token)
    api.end_session(request)
    return RedirectResponse("/driver/login", status_code=303)


@router.get("")
def chat_page(request: Request, ds: DriverSession = Depends(web_driver)):
    return render(request, "driver_chat.html", _panel_ctx(request, ds))


@router.get("/panel")
def panel(request: Request, ds: DriverSession = Depends(web_driver)):
    """Polled: messages, booking card and quick actions (the message box is not part of it, so typing is not lost)."""
    return render(request, "_chat_panel.html", _panel_ctx(request, ds))


@router.get("/threads/{thread_id}/messages")
def thread_messages(thread_id: str, request: Request, ds: DriverSession = Depends(web_driver)):
    with engine_of(request).connect() as conn:
        if not chat_view.thread_owned(conn, ds, thread_id):
            raise HTTPException(403, "That conversation is not yours.")
        view = chat_view.ChatView(thread_id, chat_view.messages(
            conn, thread_id, fixed=chat_view.fixed_replies(settings_of(request))))
    return render(request, "_chat_messages.html", _ctx(request, view=view))


@router.post("/send")
def send(request: Request, text: str = Form(""), client_message_id: str = Form(""), csrf_token: str = Form(""),
         ds: DriverSession = Depends(web_driver)):
    api.check_driver_csrf(request, csrf_token)
    res = api.send(request, ds, client_message_id.strip(), text)
    s = settings_of(request)
    flash = None
    if res.status in REFUSALS:
        flash = {"ok": False, "text": REFUSALS[res.status] or (s.driver_reply_busy if res.status == "BUSY"
                                                               else s.driver_reply_failed),
                 "detail": "", "request_id": getattr(request.state, "request_id", "")}
    resp = render(request, "_chat_send_response.html", _panel_ctx(request, ds, flash=flash, draft=text if flash else ""),
                  status=res.http_status if res.status in REFUSALS else 200)
    return resp
