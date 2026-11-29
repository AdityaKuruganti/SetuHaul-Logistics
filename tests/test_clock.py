import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from setuhaul.clock import FakeClock, SystemClock

IST = timezone(timedelta(hours=5, minutes=30))


def test_fake_clock_set_and_advance():
    clock = FakeClock(datetime(2026, 8, 4, 9, 0, tzinfo=IST))
    assert clock.now() == datetime(2026, 8, 4, 9, 0, tzinfo=IST)
    clock.advance(minutes=10)
    assert clock.now() == datetime(2026, 8, 4, 9, 10, tzinfo=IST)
    clock.advance(timedelta(hours=1))
    assert clock.now() == datetime(2026, 8, 4, 10, 10, tzinfo=IST)
    clock.set(datetime(2026, 8, 5, tzinfo=timezone.utc))
    assert clock.now().day == 5


def test_clock_is_tz_aware():
    with pytest.raises(ValueError):
        FakeClock(datetime(2026, 8, 4, 9, 0))
    assert SystemClock().now().tzinfo is not None


def test_only_system_clock_calls_now():
    src = Path(__file__).resolve().parents[1] / "src" / "setuhaul"
    offenders = []
    for path in src.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("now", "utcnow", "today")
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "datetime"):
                offenders.append((path.name, node.lineno))
    assert offenders == [("clock.py", offenders[0][1])] and len(offenders) == 1
