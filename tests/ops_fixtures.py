"""B7 API test infrastructure: its own seeded scratch database (the routing test runs the sweeper, which touches every
row), synthetic worlds, an app with a FakeClock and signed-in test clients.

Import into a test module with:  from tests.ops_fixtures import *  # noqa
"""
from __future__ import annotations

import itertools
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from setuhaul.api import create_app
from setuhaul.auth import create_user
from setuhaul.capacity import violations
from setuhaul.cli import database_name, drop_database, migrate, recreate_database
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.orders.checks import run_all_checks
from setuhaul.seed.loader import seed
from tests.capacity_fixtures import NOW, World, ist, key  # noqa: F401
from tests.conftest import SEED_CLOCK_START, scratch_url

FAST_SETTINGS = dict(password_scrypt_n=2**10)  # fast hashes in tests
PASSWORD = "correct-horse-battery"


@pytest.fixture(scope="session")
def ops_engine(test_url):
    url = scratch_url(test_url, f"{database_name(test_url)}_ops_test")
    recreate_database(url)
    migrate(url)
    eng = create_engine(url, pool_size=10, max_overflow=10)
    seed(eng, clock=FakeClock(SEED_CLOCK_START))
    run_all_checks(eng, FakeClock(SEED_CLOCK_START))
    yield eng
    eng.dispose()
    drop_database(url)


@pytest.fixture
def settings() -> Settings:
    return Settings(**FAST_SETTINGS)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


@pytest.fixture(autouse=True)
def zero_double_bookings(ops_engine):
    yield
    with ops_engine.connect() as c:
        found = violations(c)
    assert found == {}, f"double-booking invariants violated: {found}"


@pytest.fixture
def make_world(ops_engine):
    counter = itertools.count(int(datetime.now().timestamp() * 1000) % 10_000_000)

    def factory(docks: int = 1, hours: range = range(7, 19), slot_minutes: int = 60) -> World:
        return World(ops_engine, next(counter), docks, hours, slot_minutes)

    return factory


@pytest.fixture
def world(make_world) -> World:
    return make_world()


@pytest.fixture
def app(ops_engine, clock, settings):
    return create_app(engine=ops_engine, clock=clock, settings=settings)


class Api:
    """A TestClient that signs in and sends the CSRF token + a fresh idempotency key on every command."""

    def __init__(self, app, engine, username: str, role: str, facility_id: str | None = None):
        self.client = TestClient(app)
        self.username = username
        with engine.begin() as conn:
            self.user = create_user(conn, FakeClock(NOW), username=username, password=PASSWORD, role=role,
                                    facility_id=facility_id)
        self.csrf: str | None = None

    def login(self, password: str = PASSWORD):
        r = self.client.post("/api/auth/login", json={"username": self.username, "password": password})
        if r.status_code == 200:
            self.csrf = r.json()["csrf_token"]
        return r

    def get(self, path: str, **params):
        return self.client.get(path, params=params or None)

    def post(self, path: str, body: dict | None = None, *, k: str | None = None, csrf: bool = True,
             headers: dict | None = None):
        h = {"Idempotency-Key": k or key("api")}
        if csrf and self.csrf:
            h["X-CSRF-Token"] = self.csrf
        h.update(headers or {})
        return self.client.post(path, json=body or {}, headers=h)


_users = itertools.count(1)


@pytest.fixture
def make_api(app, ops_engine):
    stamp = int(datetime.now().timestamp() * 1000) % 10_000_000

    def factory(role: str = "OPS", facility_id: str | None = None, login: bool = True) -> Api:
        api = Api(app, ops_engine, f"{role.lower()}-{stamp}-{next(_users)}", role, facility_id)
        if login:
            assert api.login().status_code == 200
        return api

    return factory


@pytest.fixture
def ops(make_api) -> Api:
    return make_api("OPS")
