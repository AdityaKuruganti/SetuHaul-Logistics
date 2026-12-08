"""The numbered window list an agent reply offers. Built by code from search tool outputs (never by the LLM), saved with
the reply message, shown to the driver as a picker, and given back to the model next turn so "Option 4" maps to the
right option_id. Showing an offer reserves nothing."""
from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, text


def label_time(start: datetime, end: datetime, tzname: str) -> str:
    """Facility-local, e.g. 'Tue 8 Dec 06:00–07:45'."""
    tz = ZoneInfo(tzname)
    s, e = start.astimezone(tz), end.astimezone(tz)
    return f"{s:%a} {s.day} {s:%b} {s:%H:%M}–{e:%H:%M}"


def label_core(dock: str | None, start: datetime, end: datetime, tzname: str) -> str:
    when = label_time(start, end, tzname)
    return f"{dock} {when}" if dock else when


def button_label(n: int, dock: str | None, start: datetime, end: datetime, tzname: str) -> str:
    return f"{n} · {dock + ' · ' if dock else ''}{label_time(start, end, tzname)}"


def button_text(n: int, dock: str | None, start: datetime, end: datetime, tzname: str) -> str:
    when = label_time(start, end, tzname)
    return f"Option {n} ({dock + ', ' if dock else ''}{when})"


def add_offers(offers: list[dict[str, Any]], options, tz_of) -> list[dict[str, Any]]:
    """Append the options not yet in `offers` (de-duplicated by option_id), numbered in return order. Pure: returns a new list.
    `tz_of(facility_id) -> tz name`."""
    out = list(offers)
    seen = {o["option_id"] for o in out}
    for opt in options:
        if opt.option_id in seen:
            continue
        seen.add(opt.option_id)
        out.append({"n": len(out) + 1, "option_id": opt.option_id, "dock_code": opt.dock,
                    "window_start": opt.window_start.isoformat(), "window_end": opt.window_end.isoformat(),
                    "slot_count": opt.slot_count, "timezone": tz_of(opt.facility_id)})
    return out


def describe(o: dict[str, Any]) -> str:
    start, end = datetime.fromisoformat(o["window_start"]), datetime.fromisoformat(o["window_end"])
    return label_core(o.get("dock_code"), start, end, o["timezone"])


def persist(conn: Connection, message_id: str, offers: list[dict[str, Any]]) -> None:
    for o in offers:
        conn.execute(text(
            "INSERT INTO chat_message_options (message_id, n, option_id, dock_code, window_start, window_end, slot_count, timezone) "
            "VALUES (:m, :n, :o, :d, :s, :e, :c, :z) ON CONFLICT (message_id, n) DO NOTHING"),
            {"m": message_id, "n": o["n"], "o": o["option_id"], "d": o.get("dock_code"),
             "s": datetime.fromisoformat(o["window_start"]), "e": datetime.fromisoformat(o["window_end"]),
             "c": o["slot_count"], "z": o["timezone"]})


def load(conn: Connection, message_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(text(
        "SELECT n, option_id, dock_code, window_start, window_end, slot_count, timezone FROM chat_message_options "
        "WHERE message_id = :m ORDER BY n"), {"m": message_id}).mappings().all()
    return [dict(r) for r in rows]
