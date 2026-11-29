"""B5 test infrastructure: its own seeded scratch database (sweeps touch every row, including the seeded
bookings, so they must not share a database with the B4 tests), World builders, fact helpers and the shared
double-booking invariant check after every test.

Import with:  from tests.sweeper_fixtures import *  # noqa
"""
from __future__ import annotations

import itertools
import os
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, text

from setuhaul import capacity as cap
from setuhaul.capacity import violations
from setuhaul.capacity import results as R
from setuhaul.cli import database_name, drop_database, migrate, recreate_database
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.orders.checks import run_all_checks
from setuhaul.seed.loader import seed
from setuhaul.sweeper import run_once
from tests.capacity_fixtures import DRIVER_OF, IST, NOW, OPS_ACTOR, SYS_ACTOR, World, ist, key  # noqa: F401
from tests.conftest import SEED_CLOCK_START, scratch_url


@pytest.fixture(scope="session")
def sw_engine(test_url):
    # per-process name: two pytest processes (parallel agents / CI jobs) must never share, recreate or drop one another's
    # scratch DB; the invariant check after every test scans the whole database, so a neighbour's half-finished work
    # would show up as a violation in an unrelated test
    url = scratch_url(test_url, f"{database_name(test_url)}_sw{os.getpid()}_test")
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
    return Settings()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


@pytest.fixture(autouse=True)
def zero_double_bookings(sw_engine):
    yield
    with sw_engine.connect() as c:
        found = violations(c)
    assert found == {}, f"double-booking invariants violated: {found}"


@pytest.fixture
def make_world(sw_engine):
    counter = itertools.count(int(datetime.now().timestamp() * 1000) % 10_000_000)

    def factory(docks: int = 1, hours: range = range(7, 19), slot_minutes: int = 60) -> World:
        return World(sw_engine, next(counter), docks, hours, slot_minutes)

    return factory


@pytest.fixture
def world(make_world) -> World:
    return make_world()


class Ctx:
    """Shorthand around one World + the clock for sweeper tests."""

    def __init__(self, world: World, engine, clock: FakeClock, settings: Settings):
        self.w, self.e, self.c, self.s = world, engine, clock, settings

    # --- capacity helpers -------------------------------------------------------------------------------
    def hold(self, sid: str, hour: int = 9):
        return cap.hold_window(self.e, self.c, self.s, actor=DRIVER_OF(sid), idempotency_key=key("hold"),
                               shipment_id=sid, **self.w.window_kwargs(hour))

    def request(self, claim_id: str, sid: str):
        return cap.request_booking(self.e, self.c, self.s, actor=DRIVER_OF(sid), idempotency_key=key("req"),
                                   claim_id=claim_id)

    def requested(self, sid: str, hour: int = 9) -> str:
        h = self.hold(sid, hour)
        assert h.outcome == R.HELD, h
        assert self.request(h.claim_id, sid).outcome == R.REQUESTED
        return h.claim_id

    def booked(self, sid: str, hour: int = 9, dock: int = 0) -> str:
        r = cap.book_initial(self.e, self.c, self.s, actor=OPS_ACTOR, idempotency_key=key("book"), shipment_id=sid,
                             start_slot_id=self.w.slot(dock, hour))
        assert r.outcome == R.CONFIRMED, r
        return r.claim_id

    # --- time ----------------------------------------------------------------------------------------------
    def at(self, hour: int, minute: int = 0, second: int = 0) -> None:
        self.c.set(ist(hour, minute).replace(second=second))

    def sweep(self, jobs=None):
        """One sweep; the report covers this world's shipments only (the database is shared by all tests)."""
        return run_once(self.e, self.c, self.s, jobs=jobs).for_shipments(f"SHP-W{self.w.n}-")

    # --- facility facts (what staff would record; B7 writes these in production) ------------------------------
    def stage(self, sid: str, event_type: str, ts: datetime, dock: int | None = 0, undone: bool = False,
              unbooked: bool = False) -> None:
        with self.e.begin() as c:
            c.execute(text("""INSERT INTO facility_events (shipment_id, facility_id, event_type, dock_id, event_ts,
                              recorded_at, source, recorded_by, undone_at, is_unbooked) VALUES (:s, :f, :t, :d, :ts, :now,
                              'FACILITY_STAFF', 'staff-1', :u, :ub)"""),
                      {"s": sid, "f": self.w.facility_id, "t": event_type, "ts": ts, "now": ts,
                       "d": self.w.dock_ids[dock] if dock is not None else None,
                       "u": ts if undone else None, "ub": unbooked})

    def driver_report(self, sid: str, report_type: str, reported: datetime, received: datetime | None = None) -> None:
        with self.e.begin() as c:
            c.execute(text("""INSERT INTO driver_facility_reports (shipment_id, driver_id, facility_id, report_type,
                              reported_ts, received_at, idempotency_key) VALUES (:s, :d, :f, :t, :r, :rc, :k)"""),
                      {"s": sid, "d": f"DRV-{sid.split('SHP-')[1]}", "f": self.w.facility_id, "t": report_type,
                       "r": reported, "rc": received or reported, "k": key("rep")})

    # --- reads ----------------------------------------------------------------------------------------------------
    def alerts(self, alert_type: str | None = None, sid: str | None = None, open_only: bool = False):
        return self.w.q("SELECT * FROM ops_alerts WHERE facility_id = :f AND (CAST(:t AS text) IS NULL OR alert_type = :t) "
                        "AND (CAST(:s AS text) IS NULL OR shipment_id = :s) "
                        "AND (NOT :o OR cleared_at IS NULL) ORDER BY alert_id",
                        f=self.w.facility_id, t=alert_type, s=sid, o=open_only)

    def outbox(self, event_type: str, sid: str | None = None) -> int:
        return self.w.count("outbox", "event_type = :e AND (CAST(:s AS text) IS NULL OR shipment_id = :s)",
                            e=event_type, s=sid)

    def claim_status(self, claim_id: str) -> str:
        return self.w.claim(claim_id)["status"]

    def entry(self, entry_id: int):
        return self.w.one("SELECT * FROM waitlist_entries WHERE id = :i", i=entry_id)


@pytest.fixture
def ctx(world, sw_engine, clock, settings) -> Ctx:
    return Ctx(world, sw_engine, clock, settings)
