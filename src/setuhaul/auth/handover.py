"""Driver sign-in with a handover code (B10, Q10).

At consignment handover the driver gets a 6-digit code for that shipment (ops generates it; verified only against a
salted PBKDF2 hash in `shipment_access_codes`, plus an encrypted copy ops can view (auth/secretbox.py); regenerating revokes the old code). The driver signs in with the
code AND the truck registration; both must match an active shipment's assigned truck. The code works until delivery
(gate-out) + `handover_code_grace_min`. Failed attempts are limited per shipment code and per client, in the database
(several app tasks), with a lockout of `handover_code_lockout_window_min` after `handover_code_max_attempts` failures.

A session is a `portal_sessions` row (subject DRIVER) bound to one shipment. The shipment of every later request
comes from that row, never from the request.

No phone OTP and no DevCodeSender for drivers (the customer OTP in auth/otp.py belongs to B13).
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import Connection, Engine, text

from setuhaul.auth import secretbox
from setuhaul.clock import Clock
from setuhaul.config import Settings

OK, INVALID, LOCKED = "OK", "INVALID", "LOCKED"
_REG_STRIP = re.compile(r"[^A-Za-z0-9]")


@dataclass(frozen=True)
class DriverSession:
    session_id: str
    driver_id: str
    shipment_id: str


@dataclass(frozen=True)
class HandoverResult:
    outcome: str  # OK | INVALID | LOCKED
    session: DriverSession | None = None


def normalize_registration(value: str | None) -> str:
    """'hr 55-ab 1234' -> 'HR55AB1234': case, spaces and dashes do not matter."""
    return _REG_STRIP.sub("", value or "").upper()


# ------------------------------------------------------------------------------------------------ hashing

def _hash(code: str, salt: bytes, iterations: int) -> str:
    digest = hashlib.pbkdf2_hmac("sha256", code.encode(), salt, iterations)
    return f"pbkdf2${iterations}${salt.hex()}${digest.hex()}"


def _check(code: str, stored: str | None) -> bool:
    try:
        _, iterations, salt, digest = (stored or "").split("$")
        actual = hashlib.pbkdf2_hmac("sha256", code.encode(), bytes.fromhex(salt), int(iterations))
        return hmac.compare_digest(actual, bytes.fromhex(digest))
    except Exception:  # noqa: BLE001 - malformed hash behaves as a mismatch
        return False


# ------------------------------------------------------------------------------------------------ generate (ops)

def generate_code(conn: Connection, clock: Clock, settings: Settings, *, shipment_id: str, issued_by: str,
                  replace: bool = True) -> str:
    """Revoke the shipment's active code (if any) and issue a new one. Returns the plain code. Sign-in checks the hash;
    an encrypted copy (`code_cipher`, auth/secretbox.py) lets ops view the current code again. Open driver sessions of
    the shipment end with the old code. Raises LookupError (unknown shipment) or ValueError (cancelled / no truck;
    `ALREADY_ACTIVE` when `replace` is False and an active code exists)."""
    row = conn.execute(text("SELECT shipment_id, current_status, driver_id, vehicle_id FROM shipments "
                            "WHERE shipment_id = :s FOR UPDATE"), {"s": shipment_id}).mappings().first()
    if row is None:
        raise LookupError("SHIPMENT_NOT_FOUND")
    if row["current_status"] in ("CANCELLED", "COMPLETED"):
        raise ValueError("SHIPMENT_NOT_ACTIVE")
    if not row["driver_id"] or not row["vehicle_id"]:
        raise ValueError("NO_DRIVER_OR_TRUCK")
    if not replace and conn.execute(text("SELECT 1 FROM shipment_access_codes WHERE shipment_id = :s AND revoked_at IS NULL"),
                                    {"s": shipment_id}).first() is not None:
        raise ValueError("ALREADY_ACTIVE")
    now = clock.now()
    conn.execute(text("UPDATE shipment_access_codes SET revoked_at = :now WHERE shipment_id = :s AND revoked_at IS NULL"),
                 {"now": now, "s": shipment_id})
    conn.execute(text("UPDATE portal_sessions SET revoked_at = :now WHERE shipment_id = :s AND subject_type = 'DRIVER' "
                      "AND revoked_at IS NULL"), {"now": now, "s": shipment_id})
    code = "".join(secrets.choice("0123456789") for _ in range(settings.handover_code_digits))
    conn.execute(text("INSERT INTO shipment_access_codes (shipment_id, code_hash, code_cipher, issued_at, issued_by) "
                      "VALUES (:s, :h, :c, :now, :by)"),
                 {"s": shipment_id, "h": _hash(code, secrets.token_bytes(16), settings.handover_hash_iterations),
                  "c": secretbox.seal(code, cipher_context(shipment_id), settings), "now": now, "by": issued_by})
    return code


def cipher_context(shipment_id: str) -> str:
    return f"handover:{shipment_id}"


def current(conn: Connection, settings: Settings, shipment_id: str) -> dict | None:
    """Ops view of the active code: {code | None, generated_by, generated_at}. `code` is None for a row issued before
    the ciphertext existed (or one that no longer decrypts): ops regenerates to view. None when no active code."""
    row = conn.execute(text(
        "SELECT c.code_cipher, c.issued_at, COALESCE(u.display_name, c.issued_by) AS by FROM shipment_access_codes c "
        "LEFT JOIN ops_users u ON u.user_id::text = c.issued_by WHERE c.shipment_id = :s AND c.revoked_at IS NULL"),
        {"s": shipment_id}).mappings().first()
    if row is None:
        return None
    return {"code": secretbox.unseal(row["code_cipher"], cipher_context(shipment_id), settings),
            "generated_by": row["by"], "generated_at": row["issued_at"]}


# ------------------------------------------------------------------------------------------------ validity

_NEVER = datetime(1970, 1, 1, tzinfo=timezone.utc)


def code_valid_until(conn: Connection, settings: Settings, shipment_id: str) -> datetime | None:
    """gate-out + grace once the load is delivered; None while it is still open. A COMPLETED shipment without an
    official gate-out has no stable delivery time (`updated_at` moves and may be NULL): its code is denied."""
    gate_out = conn.execute(text(
        "SELECT max(event_ts) FROM facility_events WHERE shipment_id = :s AND event_type = 'GATE_OUT' "
        "AND undone_at IS NULL AND NOT is_unbooked"), {"s": shipment_id}).scalar_one()
    if gate_out is None:
        status = conn.execute(text("SELECT current_status FROM shipments WHERE shipment_id = :s"),
                              {"s": shipment_id}).scalar_one_or_none()
        if status == "COMPLETED":
            gate_out = _NEVER
    return None if gate_out is None else gate_out + timedelta(minutes=settings.handover_code_grace_min)


def _expired(conn, clock, settings, shipment_id: str, explicit: datetime | None) -> bool:
    now = clock.now()
    if explicit is not None and explicit <= now:
        return True
    until = code_valid_until(conn, settings, shipment_id)
    return until is not None and now > until


# ------------------------------------------------------------------------------------------------ sign in

def truck_key_of(truck_norm: str) -> str:
    """Lockout key of a truck: a hash, so the registration itself is not stored in the attempts table."""
    return hashlib.sha256(truck_norm.encode()).hexdigest()[:32]


def _lock(conn: Connection, key: str) -> None:
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": key})


def _locked(conn: Connection, clock: Clock, settings: Settings, *, client_ip: str, truck_key: str,
            shipment_ids: list[str]) -> bool:
    """Same answer for a known and an unknown truck. Failures count inside the window whatever happened since (a success
    does not reset them). (client, truck) cap; client cap over all trucks; and a per-code cap that only blocks clients
    that already failed on this truck, so the real driver on another client is not locked out by guessers."""
    since = clock.now() - timedelta(minutes=settings.handover_code_lockout_window_min)
    per_truck = conn.execute(text(
        "SELECT count(*) FROM handover_attempts WHERE client_ip = :ip AND truck_key = :tk AND shipment_id IS NULL "
        "AND NOT succeeded AND attempted_at > :since"), {"ip": client_ip, "tk": truck_key, "since": since}).scalar_one()
    if per_truck >= settings.handover_code_max_attempts:
        return True
    per_client = conn.execute(text(
        "SELECT count(*) FROM handover_attempts WHERE client_ip = :ip AND shipment_id IS NULL AND NOT succeeded "
        "AND attempted_at > :since"), {"ip": client_ip, "since": since}).scalar_one()
    if per_client >= settings.handover_client_max_attempts:
        return True
    if per_truck >= 1:
        # Failures on this truck from all clients. Keyed on the truck hash (not on the candidate shipments), so a
        # registration that exists and one that does not hit this cap at the same attempt: no oracle. Every failure
        # against a truck is also recorded on each of its shipments, so this is the per-shipment cap too.
        n = conn.execute(text("SELECT count(*) FROM handover_attempts WHERE truck_key = :tk AND shipment_id IS NULL "
                              "AND NOT succeeded AND attempted_at > :since"), {"tk": truck_key, "since": since}).scalar_one()
        if n >= settings.handover_shipment_max_attempts:
            return True
    return False


def _record(conn: Connection, clock: Clock, client_ip: str, truck_key: str, shipment_ids: list[str], ok: bool) -> None:
    """One request row (client + truck) and, for a failure, one row per candidate shipment."""
    now = clock.now()
    ins = ("INSERT INTO handover_attempts (client_ip, truck_key, shipment_id, attempted_at, succeeded) "
           "VALUES (:ip, :tk, :s, :now, :ok)")
    conn.execute(text(ins), {"ip": client_ip[:64], "tk": truck_key, "s": None, "now": now, "ok": ok})
    if ok:
        return
    for sid in shipment_ids:
        conn.execute(text(ins), {"ip": client_ip[:64], "tk": truck_key, "s": sid, "now": now, "ok": False})
        conn.execute(text("UPDATE shipment_access_codes SET failed_attempts = failed_attempts + 1, last_attempt_at = :now "
                          "WHERE shipment_id = :s AND revoked_at IS NULL"), {"now": now, "s": sid})


_DUMMY_HASH: dict[int, str] = {}


def _dummy(iterations: int) -> str:
    if iterations not in _DUMMY_HASH:
        _DUMMY_HASH[iterations] = _hash("000000", b"\x00" * 16, iterations)
    return _DUMMY_HASH[iterations]


def sign_in(engine: Engine, clock: Clock, settings: Settings, *, code: str, truck: str, client_ip: str) -> HandoverResult:
    code = (code or "").strip()
    truck_norm = normalize_registration(truck)
    ip = (client_ip or "unknown")[:64]
    tkey = truck_key_of(truck_norm)
    well_formed = (code.isdigit() and len(code) == settings.handover_code_digits and 0 < len(truck_norm) <= 32
                   and code.isascii())
    with engine.begin() as conn:
        _lock(conn, f"handover-client:{ip}")  # fixed order: client, truck, shipments (sorted)
        _lock(conn, f"handover-truck:{tkey}")
        cands = []
        if well_formed:
            cands = conn.execute(text("""
                SELECT s.shipment_id, s.driver_id, s.vehicle_id, c.code_hash, c.expires_at
                FROM vehicles v JOIN shipments s ON s.vehicle_id = v.vehicle_id
                JOIN shipment_access_codes c ON c.shipment_id = s.shipment_id AND c.revoked_at IS NULL
                WHERE upper(regexp_replace(v.registration_number, '[^A-Za-z0-9]', '', 'g')) = :reg
                  AND s.current_status <> 'CANCELLED' AND s.driver_id IS NOT NULL
                ORDER BY s.shipment_id LIMIT :n"""),
                {"reg": truck_norm, "n": settings.handover_max_candidates}).mappings().all()
        ids = [c["shipment_id"] for c in cands]
        for sid in ids:
            _lock(conn, f"handover-ship:{sid}")
        if _locked(conn, clock, settings, client_ip=ip, truck_key=tkey, shipment_ids=ids):
            return HandoverResult(LOCKED)
        match = None
        if well_formed:  # always the same number of PBKDF2 checks, known truck or not
            for i in range(settings.handover_max_candidates):
                if i < len(cands):
                    c = cands[i]
                    if _check(code, c["code_hash"]) and match is None and not _expired(
                            conn, clock, settings, c["shipment_id"], c["expires_at"]):
                        match = c
                else:
                    _check(code, _dummy(settings.handover_hash_iterations))
        if match is None:
            _record(conn, clock, ip, tkey, ids, False)
            return HandoverResult(INVALID)
        _record(conn, clock, ip, tkey, [], True)
        now = clock.now()
        sid = str(conn.execute(text(
            "INSERT INTO portal_sessions (subject_type, subject_id, shipment_id, vehicle_id, created_at, expires_at) "
            "VALUES ('DRIVER', :d, :s, :v, :now, :exp) RETURNING session_id"),
            {"d": match["driver_id"], "s": match["shipment_id"], "v": match["vehicle_id"], "now": now,
             "exp": now + timedelta(minutes=settings.driver_session_max_age_min)}).scalar_one())
        return HandoverResult(OK, DriverSession(sid, match["driver_id"], match["shipment_id"]))


# ------------------------------------------------------------------------------------------------ sessions

def driver_session(conn: Connection, clock: Clock, settings: Settings, session_id: str | None) -> DriverSession | None:
    """The live driver session: not revoked, not expired, shipment not cancelled, same driver and truck as at sign-in,
    an unrevoked code row still exists for the shipment, and the code window (delivery + grace) is not over."""
    try:
        sid = str(uuid.UUID(str(session_id)))
    except (ValueError, TypeError):
        return None
    now = clock.now()
    row = conn.execute(text("""
        SELECT p.session_id::text AS session_id, p.subject_id, p.shipment_id, p.vehicle_id AS session_vehicle,
               s.current_status, s.driver_id, s.vehicle_id,
               EXISTS (SELECT 1 FROM shipment_access_codes c WHERE c.shipment_id = p.shipment_id
                       AND c.revoked_at IS NULL AND (c.expires_at IS NULL OR c.expires_at > :now)) AS code_live
        FROM portal_sessions p JOIN shipments s ON s.shipment_id = p.shipment_id
        WHERE p.session_id = CAST(:s AS uuid) AND p.subject_type = 'DRIVER' AND p.revoked_at IS NULL
          AND p.expires_at > :now"""), {"s": sid, "now": now}).mappings().first()
    if (row is None or row["current_status"] == "CANCELLED" or row["driver_id"] != row["subject_id"]
            or not row["code_live"] or row["vehicle_id"] is None or row["vehicle_id"] != row["session_vehicle"]):
        return None
    until = code_valid_until(conn, settings, row["shipment_id"])
    if until is not None and now > until:
        return None
    return DriverSession(row["session_id"], row["subject_id"], row["shipment_id"])


def revoke_portal_session(conn: Connection, clock: Clock, session_id: str | None) -> None:
    try:
        sid = str(uuid.UUID(str(session_id)))
    except (ValueError, TypeError):
        return
    conn.execute(text("UPDATE portal_sessions SET revoked_at = :now WHERE session_id = CAST(:s AS uuid) "
                      "AND revoked_at IS NULL"), {"now": clock.now(), "s": sid})
