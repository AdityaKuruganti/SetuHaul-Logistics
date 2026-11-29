"""B12a e2e fixtures: own seeded scratch DB (real PostgreSQL), DB tracing on, fake LLM prices, a Postgres checkpointer."""
from __future__ import annotations

import itertools
from datetime import datetime

import pytest
from sqlalchemy import create_engine, text

from setuhaul.agent import make_checkpointer
from setuhaul.cli import database_name, drop_database, migrate, recreate_database
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.orders.checks import run_all_checks
from setuhaul.seed.loader import seed
from setuhaul.tracing import configure_tracing
from setuhaul.traces.exporter import DbSpanExporter
from setuhaul.traces.sqlhook import install_sql_hook
from tests.capacity_fixtures import NOW, World
from tests.conftest import SEED_CLOCK_START, scratch_url
from tests.e2e.harness import FAKE_MODEL, Env


def pytest_configure(config):
    config.addinivalue_line("markers", "e2e: B12 end-to-end replay and spike (fake LLM, real PostgreSQL)")


@pytest.fixture(scope="session")
def e2e_engine(test_url):
    url = scratch_url(test_url, f"{database_name(test_url)}_e2e_test")
    recreate_database(url)
    migrate(url)
    eng = create_engine(url, pool_size=40, max_overflow=20)
    seed(eng, clock=FakeClock(SEED_CLOCK_START))
    run_all_checks(eng, FakeClock(SEED_CLOCK_START))
    install_sql_hook(eng)
    configure_tracing(DbSpanExporter(eng))
    with eng.begin() as c:
        for unit, price in (("LLM_INPUT_TOKENS", "3.00"), ("LLM_OUTPUT_TOKENS", "15.00")):
            c.execute(text("""INSERT INTO price_book (unit, provider, model, unit_price, per_quantity, currency, effective_from)
                              VALUES (:u, 'fake', :m, :p, 1000000, 'INR', '2020-01-01+00') ON CONFLICT DO NOTHING"""),
                      {"u": unit, "m": FAKE_MODEL, "p": price})
    yield eng
    configure_tracing(None)
    eng.dispose()
    drop_database(url)


@pytest.fixture(scope="session")
def saver(e2e_engine):
    s, pool = make_checkpointer(e2e_engine)
    yield s
    pool.close()


@pytest.fixture
def make_world(e2e_engine):
    counter = itertools.count(int(datetime.now().timestamp() * 1000) % 10_000_000)

    def factory(docks: int = 3, hours: range = range(7, 19), slot_minutes: int = 60) -> World:
        return World(e2e_engine, next(counter), docks, hours, slot_minutes)

    return factory


@pytest.fixture
def env(e2e_engine, saver):
    configure_tracing(DbSpanExporter(e2e_engine))  # a CLI call in an earlier test (init_tracing) may have replaced it
    from setuhaul.notify import tracking
    from setuhaul.portal.tracking import register
    register()  # B13: consignee messages carry a tracking id
    try:
        yield Env(e2e_engine, FakeClock(NOW), Settings(), saver)
    finally:
        tracking.set_provider(None)
