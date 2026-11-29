"""One sign-in procedure for the JSON API and the HTML console: length cap, lockout by username + client IP (state in
the database), password check, failed / successful attempt record, and a server-side session."""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Engine

from setuhaul.auth.service import (
    MAX_PASSWORD_LEN, User, authenticate, create_session, login_locked, record_login_attempt,
)
from setuhaul.clock import Clock
from setuhaul.config import Settings

OK, INVALID_CREDENTIALS, TOO_MANY_ATTEMPTS, PASSWORD_TOO_LONG = (
    "OK", "INVALID_CREDENTIALS", "TOO_MANY_ATTEMPTS", "PASSWORD_TOO_LONG")


@dataclass(frozen=True)
class SignIn:
    outcome: str
    user: User | None = None
    session_id: str | None = None


def sign_in(engine: Engine, clock: Clock, settings: Settings, username: str, password: str, client_ip: str) -> SignIn:
    username, password = (username or "").strip().lower(), password or ""  # ONE normal form for lock, record, check
    if len(password) > MAX_PASSWORD_LEN or len(username) > 128:
        return SignIn(PASSWORD_TOO_LONG)  # before any hashing work
    with engine.begin() as conn:
        if login_locked(conn, clock, username, client_ip, settings.login_max_failures,
                        settings.login_lockout_window_min):
            return SignIn(TOO_MANY_ATTEMPTS)
        user = authenticate(conn, username, password)
        record_login_attempt(conn, clock, username, client_ip, user is not None)
        if user is None:
            return SignIn(INVALID_CREDENTIALS)
        return SignIn(OK, user, create_session(conn, clock, user.user_id, settings.session_max_age_min))
