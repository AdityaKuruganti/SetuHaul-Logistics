"""FastAPI dependencies: app state, the signed-session user, role checks, CSRF, idempotency header."""
from __future__ import annotations

import hmac
import ipaddress
import secrets
from typing import Callable

from fastapi import Depends, Header, HTTPException, Request, Response
from sqlalchemy import Engine

from setuhaul.api.middleware import note_role, note_shipment
from setuhaul.auth import User, session_user
from setuhaul.clock import Clock
from setuhaul.config import Settings

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
OPS_ROLES = ("OPS", "OPS_LEAD")
ALL_ROLES = ("OPS", "OPS_LEAD", "STAFF")


def engine_of(request: Request) -> Engine:
    return request.app.state.engine


def clock_of(request: Request) -> Clock:
    return request.app.state.clock


def settings_of(request: Request) -> Settings:
    return request.app.state.settings


def client_ip(request: Request) -> str:
    """The peer address as the server resolved it. Forwarded headers are never read here: uvicorn applies
    X-Forwarded-For only for peers in FORWARDED_ALLOW_IPS (the proxy / load balancer), so a client cannot choose its
    own key. Ops, driver and portal lockouts and rate limits all key on this one function."""
    host = request.client.host if request.client else ""
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return "unknown"


OPS_CSRF_COOKIE = "setuhaul_csrf"
DRIVER_CSRF_COOKIE = "setuhaul_driver_csrf"


def set_csrf_cookie(request: Request, response: Response, name: str, token: str) -> None:
    """Double-submit cookie: NOT HttpOnly, so the page can copy it into `X-CSRF-Token`. The value is the token that
    lives in the signed session, and the server compares the header with the session, never with this cookie, so a
    forged cookie cannot pass. Same Secure / SameSite flags as the session cookie."""
    s = settings_of(request)
    response.set_cookie(name, token, max_age=s.session_max_age_min * 60, path="/", httponly=False,
                        secure=s.app_env == "production" or s.cookie_cross_site,
                        samesite="none" if s.cookie_cross_site else "lax")


def clear_csrf_cookie(response: Response, name: str) -> None:
    response.delete_cookie(name, path="/")


def safe_equal(a: str, b: str) -> bool:
    """Constant-time comparison that cannot raise on non-ASCII input."""
    return hmac.compare_digest(a.encode("utf-8", "replace"), b.encode("utf-8", "replace"))


def session_user_of(request: Request) -> User | None:
    """The user of the cookie's server-side session (not revoked, not expired, user still active), else None."""
    sid = request.session.get("sid")
    if not sid:
        return None
    with engine_of(request).connect() as conn:
        return session_user(conn, clock_of(request), sid)


def current_user(request: Request) -> User:
    """The signed-in, still active user (401 otherwise). Also tells the tracing middleware the actor role."""
    user = session_user_of(request)
    if user is None:
        request.session.clear()
        raise HTTPException(401, {"outcome": "UNAUTHENTICATED"})
    note_role(request.scope, user.role)
    return user


def csrf_protect(request: Request, user: User = Depends(current_user)) -> User:
    """Unsafe methods need the session's CSRF token in `X-CSRF-Token` (the same token goes into a hidden form field
    or an HTMX header in B7b). Compared in constant time."""
    if request.method not in SAFE_METHODS and not request.scope.get("bearer_auth"):
        sent = request.headers.get("x-csrf-token", "")
        expected = request.session.get("csrf", "")
        if not expected or not safe_equal(sent, expected):
            raise HTTPException(403, {"outcome": "CSRF_FAILED"})
    return user


def require_roles(*roles: str) -> Callable[..., User]:
    def dep(user: User = Depends(csrf_protect)) -> User:
        if user.role not in roles:
            raise HTTPException(403, {"outcome": "FORBIDDEN", "reasons": ["ROLE_NOT_ALLOWED"]})
        return user
    dep.__name__ = "require_" + "_".join(r.lower() for r in roles)
    return dep


ops_only = require_roles(*OPS_ROLES)
any_staff = require_roles(*ALL_ROLES)


def idempotency_key(key: str | None = Header(default=None, alias="Idempotency-Key")) -> str:
    """Client-generated per form render / command; required on every command."""
    if not key or not key.strip() or len(key) > 128:
        raise HTTPException(400, {"outcome": "IDEMPOTENCY_KEY_REQUIRED"})
    return key.strip()


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def trace_path_shipment(request: Request) -> None:
    """Router dependency: a `shipment_id` path parameter is the trace id of the request."""
    note_shipment(request.scope, request.path_params.get("shipment_id"))
