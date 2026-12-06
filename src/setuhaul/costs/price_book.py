"""Price book maintenance: load versioned prices from a data file, list them, add a new version.

Prices never live in code. The table's exclusion constraint forbids overlapping versions of the same
(unit, provider, model, channel). `add_version` closes the currently open version at the new version's
`effective_from` (it must be later than that version's start) and inserts the new one, in one transaction.

CSV columns: unit, provider, model, channel, unit_price, per_quantity, currency, effective_from, effective_to
(blank = none / open), and optionally is_estimate (true/false/yes/no/1/0, blank = false) and note.
Timestamps are ISO 8601 with an offset. `is_estimate` marks an assumed rate: cost screens show it as estimated.
"""
from __future__ import annotations

import csv
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, text

from setuhaul.errors import InputError

UNITS = ("LLM_INPUT_TOKENS", "LLM_OUTPUT_TOKENS", "NOTIFICATION_MESSAGE", "OPS_MINUTES", "API_CALL", "INFRA_MONTH")
COLUMNS = ("unit", "provider", "model", "channel", "unit_price", "per_quantity", "currency", "effective_from",
           "effective_to", "is_estimate", "note")


def _clean(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


def _flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    v = (str(value).strip().lower() if value is not None else "")
    if v in ("", "false", "no", "0", "n", "f"):
        return False
    if v in ("true", "yes", "1", "y", "t"):
        return True
    raise InputError(f"bad is_estimate value {value!r}")


def parse_row(raw: dict[str, str | None]) -> dict[str, Any]:
    try:
        row = {
            "unit": _clean(raw.get("unit")), "provider": _clean(raw.get("provider")),
            "model": _clean(raw.get("model")), "channel": _clean(raw.get("channel")),
            "unit_price": Decimal(_clean(raw.get("unit_price")) or ""),
            "per_quantity": Decimal(_clean(raw.get("per_quantity")) or ""),
            "currency": _clean(raw.get("currency")),
            "effective_from": datetime.fromisoformat(_clean(raw.get("effective_from")) or ""),
            "effective_to": datetime.fromisoformat(v) if (v := _clean(raw.get("effective_to"))) else None,
            "is_estimate": _flag(raw.get("is_estimate")), "note": _clean(raw.get("note")),
        }
    except (InvalidOperation, ValueError) as exc:
        raise InputError(f"bad price book row: {exc}") from exc
    if row["unit"] not in UNITS:
        raise InputError(f"unknown unit {row['unit']!r}")
    if not row["currency"]:
        raise InputError("currency is required")
    if row["unit_price"] < 0 or row["per_quantity"] <= 0:
        raise InputError("unit_price must be >= 0 and per_quantity > 0")
    if row["effective_from"].tzinfo is None or (row["effective_to"] and row["effective_to"].tzinfo is None):
        raise InputError("timestamps need a UTC offset")
    return row


INSERT = text("""INSERT INTO price_book (unit, provider, model, channel, unit_price, per_quantity, currency,
                                         effective_from, effective_to, is_estimate, note)
                 VALUES (:unit, :provider, :model, :channel, :unit_price, :per_quantity, :currency,
                         :effective_from, :effective_to, :is_estimate, :note) RETURNING id""")


def load_csv(conn: Connection, path: str | Path) -> int:
    """Insert every row of the CSV (all or nothing: the caller's transaction). Overlaps raise the DB's exclusion error."""
    with open(path, newline="", encoding="utf-8") as fh:
        rows = [parse_row(r) for r in csv.DictReader(fh)]
    for row in rows:
        conn.execute(INSERT, row)
    return len(rows)


def list_prices(conn: Connection, *, current_only: bool = False, at: datetime | None = None) -> list[dict]:
    sql = "SELECT * FROM price_book"
    params: dict[str, Any] = {}
    if current_only:
        sql += " WHERE effective_from <= :at AND (effective_to IS NULL OR :at < effective_to)"
        params["at"] = at
    sql += " ORDER BY unit, coalesce(provider,''), coalesce(model,''), coalesce(channel,''), effective_from"
    return [dict(r) for r in conn.execute(text(sql), params).mappings()]


def add_version(conn: Connection, *, unit: str, unit_price: Decimal, per_quantity: Decimal, currency: str,
                effective_from: datetime, provider: str | None = None, model: str | None = None,
                channel: str | None = None, is_estimate: bool = False, note: str | None = None) -> int:
    """New version of one price from `effective_from`; the open version is closed at that instant."""
    row = parse_row({"unit": unit, "provider": provider, "model": model, "channel": channel,
                     "unit_price": str(unit_price), "per_quantity": str(per_quantity), "currency": currency,
                     "effective_from": effective_from.isoformat(), "effective_to": None,
                     "is_estimate": is_estimate, "note": note})
    key = {"unit": row["unit"], "provider": row["provider"] or "", "model": row["model"] or "",
           "channel": row["channel"] or ""}
    open_row = conn.execute(text(
        """SELECT id, effective_from FROM price_book
           WHERE unit = :unit AND coalesce(provider,'') = :provider AND coalesce(model,'') = :model
             AND coalesce(channel,'') = :channel AND effective_to IS NULL FOR UPDATE"""), key).mappings().first()
    if open_row is not None:
        if row["effective_from"] <= open_row["effective_from"]:
            raise InputError("the new version must start after the current version starts")
        conn.execute(text("UPDATE price_book SET effective_to = :t WHERE id = :id"),
                     {"t": row["effective_from"], "id": open_row["id"]})
    return conn.execute(INSERT, row).scalar_one()


def reset_from_csv(conn: Connection, path: str | Path) -> tuple[int, int]:
    """Delete EVERY price row and load the CSV, in the caller's transaction. Returns (deleted, loaded)."""
    with open(path, newline="", encoding="utf-8") as fh:
        rows = [parse_row(r) for r in csv.DictReader(fh)]  # parse first: a bad file deletes nothing
    deleted = conn.execute(text("DELETE FROM price_book")).rowcount
    for row in rows:
        conn.execute(INSERT, row)
    return deleted, len(rows)


def set_infra_month(conn: Connection, month_start: datetime, month_end: datetime, *, amount: Decimal, currency: str,
                    is_estimate: bool, note: str | None) -> int:
    """Upsert the INFRA_MONTH price (the AWS bill) for exactly [month_start, month_end), in the caller's transaction.
    INFRA_MONTH rows inside the month are deleted; one that starts before it is closed at the month start; one that
    starts inside it is deleted (an open-ended placeholder is replaced, not kept). The new row is then inserted."""
    if amount < 0:
        raise InputError("amount must be >= 0")
    if not currency or not currency.strip():
        raise InputError("currency is required")
    conn.execute(text(
        """DELETE FROM price_book WHERE unit = 'INFRA_MONTH' AND effective_from >= :s
             AND effective_from < :e"""), {"s": month_start, "e": month_end})
    conn.execute(text(
        """UPDATE price_book SET effective_to = :s WHERE unit = 'INFRA_MONTH' AND effective_from < :s
             AND (effective_to IS NULL OR effective_to > :s)"""), {"s": month_start})
    row = parse_row({"unit": "INFRA_MONTH", "unit_price": str(amount), "per_quantity": "1", "currency": currency.strip(),
                     "effective_from": month_start.isoformat(), "effective_to": month_end.isoformat(),
                     "is_estimate": is_estimate, "note": note})
    return conn.execute(INSERT, row).scalar_one()
