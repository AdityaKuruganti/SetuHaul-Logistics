"""User-entered local times (B16). An endpoint that takes a time also accepts `<field>_local` = `YYYY-MM-DDTHH:MM`
(a browser `datetime-local` value); the api reads it in the facility's time zone (or `default_timezone` for traces and
costs), so the page never does time-zone arithmetic. Presentation of input only: no business rule here."""
from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from setuhaul.errors import InputError

LOCAL_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?")  # matched with fullmatch


def parse_local(value: str | None, tz: str | None, default_tz: str) -> datetime | None:
    """'2026-08-10T09:05' read in `tz` (an unknown zone falls back to `default_tz`). Blank -> None."""
    if not value or not value.strip():
        return None
    value = value.strip()
    if not LOCAL_RE.fullmatch(value):
        raise InputError("That date and time is not valid. Use YYYY-MM-DDTHH:MM.")
    try:
        zone = ZoneInfo(tz or default_tz)
    except Exception:  # noqa: BLE001 - unknown zone name
        zone = ZoneInfo(default_tz)
    return datetime.fromisoformat(value).replace(tzinfo=zone)
