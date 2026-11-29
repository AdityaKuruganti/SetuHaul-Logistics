"""Sign-in / sign-out / who-am-I. The session is a signed HttpOnly cookie (Starlette SessionMiddleware, secret from
settings); the session holds only the user id and the CSRF token. B16: login and `GET /auth/me` also set the
double-submit CSRF cookie (`setuhaul_csrf`, readable by the page) whose value is the session's token."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from setuhaul.api import schemas as m
from setuhaul.api.deps import (
    OPS_CSRF_COOKIE, clear_csrf_cookie, client_ip, clock_of, csrf_protect, current_user, engine_of, new_csrf_token,
    set_csrf_cookie, settings_of,
)
from setuhaul.api.middleware import note_role
from setuhaul.auth import User, revoke_session
from setuhaul.auth.handover import revoke_portal_session
from setuhaul.auth.signin import sign_in

router = APIRouter(prefix="/auth", tags=["auth"])


class Login(BaseModel):
    username: str
    password: str


def _me(user: User, csrf: str) -> dict:
    return {"user_id": user.user_id, "username": user.username, "display_name": user.display_name, "role": user.role,
            "facility_id": user.facility_id, "csrf_token": csrf}


@router.post("/login", response_model=m.Me, responses={
    400: {"model": m.Problem, "description": "Credentials too long"},
    401: {"model": m.Problem, "description": "INVALID_CREDENTIALS"},
    429: {"model": m.Problem, "description": "TOO_MANY_ATTEMPTS (lockout per username + client IP)"}})
def login(body: Login, request: Request, response: Response) -> dict:
    """Signs in, starts a new session and sets the `setuhaul_session` (HttpOnly) and `setuhaul_csrf` cookies. The body
    repeats the CSRF token for cross-origin pages that cannot read the cookie."""
    result = sign_in(engine_of(request), clock_of(request), settings_of(request), body.username, body.password,
                     client_ip(request))
    if result.outcome == "TOO_MANY_ATTEMPTS":
        raise HTTPException(429, {"outcome": "TOO_MANY_ATTEMPTS"})
    if result.outcome == "PASSWORD_TOO_LONG":
        raise HTTPException(400, {"outcome": "INVALID_REQUEST", "reasons": ["CREDENTIALS_TOO_LONG"]})
    if result.user is None:
        raise HTTPException(401, {"outcome": "INVALID_CREDENTIALS"})
    old_sid, old_driver_sid = request.session.get("sid"), request.session.get("driver_sid")
    if old_sid or old_driver_sid:  # a re-login ends the sessions this browser held, server side as well as the cookie
        with engine_of(request).begin() as conn:
            if old_sid:
                revoke_session(conn, clock_of(request), old_sid)
            if old_driver_sid:
                revoke_portal_session(conn, clock_of(request), old_driver_sid)
    request.session.clear()  # new session on sign-in
    request.session["sid"] = result.session_id
    request.session["csrf"] = new_csrf_token()
    note_role(request.scope, result.user.role)
    set_csrf_cookie(request, response, OPS_CSRF_COOKIE, request.session["csrf"])
    return _me(result.user, request.session["csrf"])


@router.post("/logout", response_model=m.SimpleOutcome, responses={403: {"model": m.Problem}})
def logout(request: Request, response: Response, user: User = Depends(csrf_protect)) -> dict:
    with engine_of(request).begin() as conn:
        revoke_session(conn, clock_of(request), request.session.get("sid"))
    request.session.clear()
    clear_csrf_cookie(response, OPS_CSRF_COOKIE)
    return {"outcome": "OK"}


@router.get("/me", response_model=m.Me, responses={401: {"model": m.Problem}})
def me(request: Request, response: Response, user: User = Depends(current_user)) -> dict:
    """Who am I; refreshes the CSRF cookie from the session so a page reload can read it again."""
    csrf = request.session.get("csrf", "")
    if csrf:
        set_csrf_cookie(request, response, OPS_CSRF_COOKIE, csrf)
    return _me(user, csrf)
