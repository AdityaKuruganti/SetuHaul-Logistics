"""Authenticated encryption for the two secrets ops may view again: the current handover code and tracking id.

User decision 2026-11-27: ops sees the active value again (it used to be shown once). The hash columns stay the only
thing sign-in and portal lookup use; the ciphertext is for display only.

* Fernet (AES-128-CBC + HMAC-SHA256, random IV, timestamped): tampering or a wrong key makes `unseal` return None.
* Key: `Settings.secret_box_key` when set, else derived from `session_secret` (domain-separated). Either way the Fernet
  key is a SHA-256 of "secretbox:" + the string, so any string works. Rotating the key makes old ciphertexts unreadable;
  the UI then says "regenerate to view".
* The ciphertext is bound to a context (`kind:shipment_id`), so a value copied to another row or kind does not open.
* The plain value must never reach logs, spans, usage_events, audit payloads or error bodies.
"""
from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from setuhaul.config import Settings, get_settings


def _fernet(settings: Settings) -> Fernet:
    secret = settings.secret_box_key or settings.session_secret
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(f"secretbox:{secret}".encode()).digest()))


def seal(plain: str, context: str, settings: Settings | None = None) -> str:
    return _fernet(settings or get_settings()).encrypt(f"{context}\x00{plain}".encode()).decode()


def unseal(token: str | None, context: str, settings: Settings | None = None) -> str | None:
    """The plain value, or None when there is no ciphertext, it was tampered with, the key changed or the context differs."""
    if not token:
        return None
    try:
        raw = _fernet(settings or get_settings()).decrypt(token.encode()).decode()
    except (InvalidToken, ValueError, UnicodeError):
        return None
    ctx, sep, plain = raw.partition("\x00")
    return plain if sep and ctx == context else None
