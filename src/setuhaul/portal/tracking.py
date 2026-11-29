"""Customer tracking ids (B13, Q13).

`TRK-XXXX-XXXX`: 8 symbols of a 32-symbol unambiguous alphabet from a CSPRNG (40 bits). Never derived from the
shipment id or order reference. Stored only as an HMAC (`order_tracking_ids.id_hash`); the plain id is returned once,
at creation. A shipment gets exactly ONE tracking id, ever (user decision 2026-11-27, Q14): unique index on
`shipment_id`, no regenerate, no second generation.

Validity: from creation until `tracking_link_expiry_days` after delivery (latest gate-out / unload end; a COMPLETED or
CANCELLED order without such an event expires from its last update). Unknown, malformed, revoked and expired ids are
all `None` from `resolve`, so the caller can give one identical answer.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta

from sqlalchemy import Connection, text

from setuhaul.auth import secretbox
from setuhaul.clock import Clock
from setuhaul.config import Settings, get_settings

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 24 letters (no I, O) + digits 2-9 = 32 symbols
_SHAPE = re.compile(r"TRK([A-Z2-9]{8})")
_DEFAULT_SECRET = "dev-only-tracking-secret"


def generate_tracking_id() -> str:
    body = "".join(secrets.choice(ALPHABET) for _ in range(8))
    return f"TRK-{body[:4]}-{body[4:]}"


def normalize(code: str | None) -> str | None:
    """'trk 7k2m-9pq4' -> 'TRK-7K2M-9PQ4'; None when it cannot be a tracking id (never raises)."""
    if not isinstance(code, str) or len(code) > 64:
        return None
    m = _SHAPE.fullmatch(re.sub(r"[\s-]", "", code).upper())
    if m is None or any(ch not in ALPHABET for ch in m.group(1)):
        return None
    return f"TRK-{m.group(1)[:4]}-{m.group(1)[4:]}"


def _key(settings: Settings) -> bytes:
    secret = settings.tracking_id_secret
    if secret == _DEFAULT_SECRET:  # no dedicated secret configured: derive one from the session secret
        secret = f"tracking:{settings.session_secret}"
    return secret.encode()


def hash_tracking_id(code: str, settings: Settings | None = None) -> str:
    canonical = normalize(code) or str(code)
    return hmac.new(_key(settings or get_settings()), canonical.encode(), hashlib.sha256).hexdigest()


# ------------------------------------------------------------------------------------------------ issue

def issue(conn: Connection, shipment_id: str, actor: str | None, clock: Clock,
          settings: Settings | None = None) -> str:
    """Issue the shipment's one and only tracking id. Returns the plain id; an encrypted copy (`id_cipher`,
    auth/secretbox.py) lets ops view it again. Raises LookupError for an unknown shipment and ValueError("ALREADY_ISSUED")
    when any id (even revoked / expired legacy) exists. Serialised per shipment by the shipment row lock; the unique
    index on `shipment_id` is the DB-level backstop."""
    settings = settings or get_settings()
    if conn.execute(text("SELECT 1 FROM shipments WHERE shipment_id = :s FOR UPDATE"), {"s": shipment_id}).first() is None:
        raise LookupError("SHIPMENT_NOT_FOUND")
    if conn.execute(text("SELECT 1 FROM order_tracking_ids WHERE shipment_id = :s"), {"s": shipment_id}).first() is not None:
        raise ValueError("ALREADY_ISSUED")
    code = generate_tracking_id()
    conn.execute(text("INSERT INTO order_tracking_ids (shipment_id, id_hash, id_cipher, created_at, created_by) "
                      "VALUES (:s, :h, :c, :now, :by)"),
                 {"s": shipment_id, "h": hash_tracking_id(code, settings),
                  "c": secretbox.seal(code, cipher_context(shipment_id), settings), "now": clock.now(), "by": actor})
    return code


def cipher_context(shipment_id: str) -> str:
    return f"tracking:{shipment_id}"


def current(conn: Connection, shipment_id: str, settings: Settings | None = None) -> dict | None:
    """Ops view of the shipment's one id: {tracking_id | None, generated_by, generated_at}; the id is None for a row
    issued before the ciphertext existed. None when none was issued. A revoked legacy row is still shown."""
    row = conn.execute(text(
        "SELECT t.id_cipher, t.created_at, COALESCE(u.display_name, t.created_by) AS by FROM order_tracking_ids t "
        "LEFT JOIN ops_users u ON u.user_id::text = t.created_by WHERE t.shipment_id = :s"),
        {"s": shipment_id}).mappings().first()
    if row is None:
        return None
    return {"tracking_id": secretbox.unseal(row["id_cipher"], cipher_context(shipment_id), settings or get_settings()),
            "generated_by": row["by"], "generated_at": row["created_at"]}


def create_if_none(conn: Connection, shipment_id: str, clock: Clock, settings: Settings | None = None) -> str | None:
    """For consignee messages: create the shipment's id and return it, or None when one was already issued."""
    if conn.execute(text("SELECT 1 FROM shipments WHERE shipment_id = :s FOR UPDATE"), {"s": shipment_id}).first() is None:
        return None
    try:
        return issue(conn, shipment_id, "SYSTEM", clock, settings)
    except ValueError:
        return None


def link_provider(conn: Connection, shipment_id: str) -> str | None:
    """The `notify.tracking.link_for` hook (B11): create-if-none with the real clock and settings."""
    from setuhaul.clock import SystemClock
    return create_if_none(conn, shipment_id, SystemClock())


def register() -> None:
    from setuhaul.notify import tracking as hook
    hook.set_provider(link_provider)


# ------------------------------------------------------------------------------------------------ validity

def delivered_at(conn: Connection, shipment_id: str) -> datetime | None:
    """When the order was delivered (or ended): latest official gate-out / unload end; for a COMPLETED / CANCELLED order
    without one, its last update. None while the order is open."""
    ts = conn.execute(text(
        "SELECT max(event_ts) FROM facility_events WHERE shipment_id = :s AND event_type IN ('GATE_OUT', 'UNLOAD_END') "
        "AND undone_at IS NULL AND NOT is_unbooked"), {"s": shipment_id}).scalar_one()
    if ts is not None:
        return ts
    row = conn.execute(text("SELECT current_status, updated_at FROM shipments WHERE shipment_id = :s"),
                       {"s": shipment_id}).first()
    if row is not None and row[0] in ("COMPLETED", "CANCELLED"):
        return row[1]
    return None


def expires_at(conn: Connection, shipment_id: str, settings: Settings | None = None) -> datetime | None:
    d = delivered_at(conn, shipment_id)
    return None if d is None else d + timedelta(days=(settings or get_settings()).tracking_link_expiry_days)


def resolve(conn: Connection, code: str | None, clock: Clock, settings: Settings | None = None) -> str | None:
    """The shipment this id opens, or None (unknown, malformed, revoked or expired: indistinguishable)."""
    settings = settings or get_settings()
    canonical = normalize(code)
    if canonical is None:
        return None
    sid = conn.execute(text("SELECT shipment_id FROM order_tracking_ids WHERE id_hash = :h AND revoked_at IS NULL"),
                       {"h": hash_tracking_id(canonical, settings)}).scalar_one_or_none()
    if sid is None:
        return None
    end = expires_at(conn, sid, settings)
    if end is not None and clock.now() >= end:
        return None
    return sid


def active_info(conn: Connection, shipment_id: str) -> dict | None:
    """What ops may see of the shipment's id: when it was issued and by whom (never the id)."""
    row = conn.execute(text("SELECT created_at, created_by FROM order_tracking_ids WHERE shipment_id = :s"), {"s": shipment_id}).mappings().first()
    return dict(row) if row else None
