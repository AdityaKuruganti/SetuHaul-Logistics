"""Generic idempotent command runner for B7 commands (facility steps, escalation actions, manual pickups, ...).

Same contract as the capacity runner: one transaction; the request is hashed and looked up under an advisory
lock on the key; same key + same request returns the stored answer (marked replayed); same key + a different
request returns the caller's `reused` answer. Only FINAL answers are stored (`store(result)`); refusals roll
the transaction back and are never stored (a retry runs again). Uses the shared `idempotency_keys` table with a
key prefix per command family so keys cannot collide with capacity keys.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Callable, TypeVar

from sqlalchemy import Connection, Engine, text

from setuhaul import db
from setuhaul.clock import Clock

R = TypeVar("R")


def enc(value: Any) -> Any:
    if isinstance(value, datetime):
        return {"__dt__": value.isoformat()}
    if isinstance(value, (list, tuple)):
        return [enc(v) for v in value]
    if isinstance(value, dict):
        return {k: enc(v) for k, v in value.items()}
    return value


def dec(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"__dt__"}:
            return datetime.fromisoformat(value["__dt__"])
        return {k: dec(v) for k, v in value.items()}
    if isinstance(value, list):
        return [dec(v) for v in value]
    return value


def _norm(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, dict):
        return {k: _norm(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_norm(v) for v in value]
    return value


def request_hash(op: str, actor: str, request: dict[str, Any]) -> str:
    blob = json.dumps({"op": op, "actor": actor, "request": _norm(request)}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def run_idempotent(
    engine: Engine, clock: Clock, *, op: str, key: str, actor: str, request: dict[str, Any],
    body: Callable[[Connection], R], to_dict: Callable[[R], dict], from_dict: Callable[[dict], R],
    store: Callable[[R], bool], refusal_types: tuple[type[BaseException], ...],
    on_refusal: Callable[[BaseException], R], reused: Callable[[], R],
    mark_replay: Callable[[R], R],
) -> R:
    if not key or not isinstance(key, str):
        raise ValueError("idempotency_key is required")
    full_key = f"b7:{key}"
    req_hash = request_hash(op, actor, request)
    try:
        with db.transaction(engine) as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"idem:{full_key}"})
            row = conn.execute(
                text("SELECT operation, request_hash, response FROM idempotency_keys WHERE key = :k"),
                {"k": full_key}).mappings().first()
            if row is not None:
                if row["operation"] != op or row["request_hash"] != req_hash:
                    return reused()
                return mark_replay(from_dict(dec(row["response"])))
            result = body(conn)
            if store(result):
                conn.execute(
                    text("INSERT INTO idempotency_keys (key, operation, request_hash, response, created_at) "
                         "VALUES (:k, :op, :h, CAST(:r AS jsonb), :now)"),
                    {"k": full_key, "op": op, "h": req_hash, "r": json.dumps(enc(to_dict(result))),
                     "now": clock.now()})
            return result
    except refusal_types as exc:
        return on_refusal(exc)
