"""Clock abstraction. Only SystemClock may call datetime.now()."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime:  # always tz-aware
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FakeClock:
    def __init__(self, start: datetime):
        self._now = self._check(start)

    @staticmethod
    def _check(value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("clock time must be timezone-aware")
        return value

    def now(self) -> datetime:
        return self._now

    def set(self, value: datetime) -> None:
        self._now = self._check(value)

    def advance(self, delta: timedelta | None = None, **kwargs) -> datetime:
        self._now = self._now + (delta if delta is not None else timedelta(**kwargs))
        return self._now
