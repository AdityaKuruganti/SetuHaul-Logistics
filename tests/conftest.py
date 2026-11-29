"""Test fixtures. Real PostgreSQL (TEST_DATABASE_URL); schema built once per session via Alembic."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from setuhaul.clock import FakeClock
from setuhaul.cli import database_name, drop_database, migrate, recreate_database
from setuhaul.config import get_settings
from setuhaul.orders.checks import run_all_checks
from setuhaul.seed.loader import seed

SEED_CLOCK_START = datetime(2026, 8, 4, 8, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))


@pytest.fixture(scope="session")
def test_url() -> str:
    url = get_settings().test_database_url
    name = database_name(url) or ""
    if not name.endswith("_test"):
        pytest.exit(f"refusing to run: TEST_DATABASE_URL database {name!r} must end in _test", returncode=2)
    return url


def scratch_url(base: str, name: str) -> str:
    assert name.endswith("_test")
    return make_url(base).set(database=name).render_as_string(hide_password=False)


@pytest.fixture
def scratch_db(test_url):
    """Factory for throwaway databases (names end in _test); all are dropped afterwards."""
    created: list[str] = []

    def make(name: str) -> str:
        url = scratch_url(test_url, name)
        created.append(url)
        return url

    yield make
    for url in created:
        drop_database(url)


@pytest.fixture(scope="session")
def engine(test_url):
    recreate_database(test_url)
    migrate(test_url)
    eng = create_engine(test_url)
    seed(eng, clock=FakeClock(SEED_CLOCK_START))
    run_all_checks(eng, FakeClock(SEED_CLOCK_START))  # B2: every seeded order has a current check row
    yield eng
    eng.dispose()


@pytest.fixture
def conn(engine):
    """A connection inside a transaction that is always rolled back (test isolation)."""
    connection = engine.connect()
    trans = connection.begin()
    try:
        yield connection
    finally:
        trans.rollback()
        connection.close()
