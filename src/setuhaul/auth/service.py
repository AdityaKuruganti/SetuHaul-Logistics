"""Users and passwords. Passwords: stdlib scrypt with a random salt, format
`scrypt$<n>$<r>$<p>$<salt b64>$<hash b64>`; verified in constant time. Unknown users still pay a hash
(no timing oracle for usernames)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import Connection, text

from setuhaul.clock import Clock
from setuhaul.config import get_settings

ROLES = ("OPS", "OPS_LEAD", "STAFF")
_R, _P, _DKLEN = 8, 1, 32


@dataclass(frozen=True)
class User:
    user_id: int
    username: str
    display_name: str
    role: str
    facility_id: str | None
    active: bool = True

    @property
    def is_ops(self) -> bool:
        return self.role in ("OPS", "OPS_LEAD")


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def _scrypt(password: str, salt: bytes, n: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=_R, p=_P, dklen=_DKLEN, maxmem=128 * 1024 * 1024)


def hash_password(password: str, n: int | None = None) -> str:
    if not password or len(password) < 8:
        raise ValueError("password must be at least 8 characters")
    n = n or get_settings().password_scrypt_n
    salt = secrets.token_bytes(16)
    return f"scrypt${n}${_R}${_P}${_b64(salt)}${_b64(_scrypt(password, salt, n))}"


_DUMMY = None


def verify_password(password: str, stored: str | None) -> bool:
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password("not-a-real-password")
    try:
        _, n, _r, _p, salt, digest = (stored or _DUMMY).split("$")
        expected = base64.b64decode(digest)
        actual = _scrypt(password, base64.b64decode(salt), int(n))
    except Exception:  # malformed hash: behave as a mismatch
        return False
    return hmac.compare_digest(actual, expected) and stored is not None


def _user(row) -> User:
    return User(row["user_id"], row["username"], row["display_name"], row["role"], row["facility_id"],
                row["active_flag"])


def create_user(conn: Connection, clock: Clock, *, username: str, password: str, role: str,
                display_name: str | None = None, facility_id: str | None = None) -> User:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    username = username.strip()
    if not username:
        raise ValueError("username is required")
    if role == "STAFF" and not facility_id:
        raise ValueError("a STAFF user needs a facility_id")
    row = conn.execute(
        text("""INSERT INTO ops_users (username, display_name, role, facility_id, password_hash, created_at)
                VALUES (:u, :d, :r, :f, :h, :now)
                RETURNING user_id, username, display_name, role, facility_id, active_flag"""),
        {"u": username, "d": display_name or username, "r": role, "f": facility_id,
         "h": hash_password(password), "now": clock.now()}).mappings().one()
    return _user(row)


def set_password(conn: Connection, clock: Clock, *, username: str, password: str) -> User:
    """Set or reset the password of an existing console user: revokes that user's open sessions, clears the sign-in
    failure counters and writes an audit row (never the password or hash), all in the caller's transaction."""
    from setuhaul.ledger import write_audit
    h = hash_password(password)
    row = conn.execute(
        text("SELECT user_id, username, display_name, role, facility_id, active_flag FROM ops_users "
             "WHERE lower(username) = lower(:u) FOR UPDATE"), {"u": (username or "").strip()}).mappings().first()
    if not row:
        raise ValueError("no such user")
    conn.execute(text("UPDATE ops_users SET password_hash = :h WHERE user_id = :i"), {"h": h, "i": row["user_id"]})
    conn.execute(text("UPDATE ops_sessions SET revoked_at = :now WHERE user_id = :i AND revoked_at IS NULL"),
                 {"now": clock.now(), "i": row["user_id"]})
    conn.execute(text("DELETE FROM login_attempts WHERE lower(username) = lower(:u)"), {"u": row["username"]})
    write_audit(conn, clock, action="PASSWORD_SET", entity_type="ops_user", entity_id=str(row["user_id"]),
                shipment_id=None, actor_type="SYSTEM", actor_ref="cli")
    return _user(row)


def get_user(conn: Connection, user_id: int) -> User | None:
    row = conn.execute(
        text("SELECT user_id, username, display_name, role, facility_id, active_flag FROM ops_users "
             "WHERE user_id = :i"), {"i": user_id}).mappings().first()
    return _user(row) if row else None


def authenticate(conn: Connection, username: str, password: str) -> User | None:
    row = conn.execute(
        text("SELECT user_id, username, display_name, role, facility_id, active_flag, password_hash FROM ops_users "
             "WHERE lower(username) = lower(:u)"), {"u": (username or "").strip()}).mappings().first()
    ok = verify_password(password or "", row["password_hash"] if row else None)
    if not row or not ok or not row["active_flag"]:
        return None
    return _user(row)


# ------------------------------------------------------------------------------------------------ sessions

MAX_PASSWORD_LEN = 256


def create_session(conn: Connection, clock: Clock, user_id: int, ttl_min: int) -> str:
    """A server-side session; the cookie holds only its id."""
    now = clock.now()
    return str(conn.execute(
        text("INSERT INTO ops_sessions (user_id, created_at, expires_at) VALUES (:u, :now, :exp) RETURNING session_id"),
        {"u": user_id, "now": now, "exp": now + timedelta(minutes=ttl_min)}).scalar_one())


def session_user(conn: Connection, clock: Clock, session_id: str | None) -> User | None:
    """The active user of a session that is neither revoked nor expired, else None."""
    try:
        sid = str(uuid.UUID(str(session_id)))
    except (ValueError, TypeError):
        return None
    row = conn.execute(
        text("""SELECT u.user_id, u.username, u.display_name, u.role, u.facility_id, u.active_flag
                FROM ops_sessions s JOIN ops_users u ON u.user_id = s.user_id
                WHERE s.session_id = CAST(:s AS uuid) AND s.revoked_at IS NULL AND s.expires_at > :now"""),
        {"s": sid, "now": clock.now()}).mappings().first()
    return _user(row) if row and row["active_flag"] else None


def revoke_session(conn: Connection, clock: Clock, session_id: str | None) -> None:
    try:
        sid = str(uuid.UUID(str(session_id)))
    except (ValueError, TypeError):
        return
    conn.execute(text("UPDATE ops_sessions SET revoked_at = :now WHERE session_id = CAST(:s AS uuid) "
                      "AND revoked_at IS NULL"), {"s": sid, "now": clock.now()})


# ------------------------------------------------------------------------------------------------ sign-in throttle

def login_locked(conn: Connection, clock: Clock, username: str, client_ip: str, max_failures: int,
                 window_min: int) -> bool:
    """True when this username + client IP already failed `max_failures` times inside the window (failures before
    the last success do not count)."""
    now = clock.now()
    n = conn.execute(
        text("""SELECT count(*) FROM login_attempts a WHERE lower(a.username) = lower(:u) AND a.client_ip = :ip
                AND NOT a.succeeded AND a.attempted_at > :since
                AND a.attempted_at > COALESCE((SELECT max(b.attempted_at) FROM login_attempts b
                    WHERE lower(b.username) = lower(:u) AND b.client_ip = :ip AND b.succeeded), '-infinity')"""),
        {"u": username[:128], "ip": client_ip[:64], "since": now - timedelta(minutes=window_min)}).scalar_one()
    return n >= max_failures


def record_login_attempt(conn: Connection, clock: Clock, username: str, client_ip: str, succeeded: bool) -> None:
    conn.execute(text("INSERT INTO login_attempts (username, client_ip, attempted_at, succeeded) "
                      "VALUES (:u, :ip, :now, :ok)"),
                 {"u": username[:128], "ip": client_ip[:64], "now": clock.now(), "ok": succeeded})
