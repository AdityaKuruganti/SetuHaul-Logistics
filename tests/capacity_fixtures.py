"""B4 test infrastructure: a dedicated seeded database (committed data, real threads), a synthetic-world
builder and the shared invariant check that runs after every capacity test.

Import into a test module with:  from tests.capacity_fixtures import *  # noqa
"""
from __future__ import annotations

import itertools
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text

from setuhaul.capacity import Actor, DRIVER, OPS, SYSTEM, violations
from setuhaul.cli import database_name, drop_database, migrate, recreate_database
from setuhaul.clock import FakeClock
from setuhaul.config import Settings, get_settings
from setuhaul.orders.checks import run_all_checks
from setuhaul.seed.loader import seed
from tests.conftest import SEED_CLOCK_START, scratch_url

IST = timezone(timedelta(hours=5, minutes=30))
DAY = 10  # synthetic worlds live on 2026-08-10
NOW = datetime(2026, 8, 10, 6, 0, tzinfo=IST)

OPS_ACTOR = Actor(OPS, "ops-1")
SYS_ACTOR = Actor(SYSTEM, "sweeper")

_counter = itertools.count(1)


def ist(hour: int, minute: int = 0, day: int = DAY) -> datetime:
    return datetime(2026, 8, day, hour, minute, tzinfo=IST)


def key(prefix: str = "k") -> str:
    return f"{prefix}-{next(_counter)}"


@pytest.fixture(scope="session")
def cap_engine(test_url):
    # derived from the test DB name so developers with different TEST_DATABASE_URLs never collide
    url = scratch_url(test_url, f"{database_name(test_url)}_b4_test")
    recreate_database(url)
    migrate(url)
    eng = create_engine(url, pool_size=5, max_overflow=0)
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
def zero_double_bookings(cap_engine):
    """Shared invariant check: every capacity test ends with zero invariant violations."""
    yield
    with cap_engine.connect() as c:
        found = violations(c)
    assert found == {}, f"double-booking invariants violated: {found}"


class World:
    """One synthetic facility with `docks` STANDARD docks and hourly slots, plus shipment factories."""

    def __init__(self, engine, n: int, docks: int, hours: range, slot_minutes: int = 60):
        self.engine, self.n, self.slot_minutes = engine, n, slot_minutes
        self.facility_id = f"FAC-W{n}"
        self.dock_ids = [f"DOCK-W{n}-D{i + 1}" for i in range(docks)]
        self.carrier_id = f"CAR-W{n}"
        self._ship = itertools.count(1)
        with engine.begin() as c:
            vt = c.execute(text("SELECT vehicle_type_code FROM vehicle_types LIMIT 1")).scalar_one()
            self.vehicle_type = vt
            c.execute(text("INSERT INTO carriers (carrier_id, carrier_name) VALUES (:i, :n)"),
                      {"i": self.carrier_id, "n": f"Carrier W{n}"})
            c.execute(text("""INSERT INTO facilities (facility_id, facility_name, city, state, timezone, open_time,
                              close_time) VALUES (:f, :n, 'Jaipur', 'Rajasthan', 'Asia/Kolkata', '06:00', '22:00')"""),
                      {"f": self.facility_id, "n": f"World {n}"})
            for i, d in enumerate(self.dock_ids):
                c.execute(text("""INSERT INTO docks (dock_id, facility_id, dock_code, dock_type, supports_refrigerated,
                                  max_vehicle_weight_kg) VALUES (:d, :f, :code, 'STANDARD', false, 30000)"""),
                          {"d": d, "f": self.facility_id, "code": f"D{i + 1}"})
            for i, d in enumerate(self.dock_ids):
                for h in hours:  # every `slot_minutes` from hh:00 to the end of hour h
                    for m in range(0, 60, slot_minutes):
                        c.execute(text("""INSERT INTO appointment_slots (slot_id, facility_id, dock_id, slot_start_ts,
                                          slot_end_ts, slot_status, created_at) VALUES (:s, :f, :d, :a, :b, 'OPEN', :now)"""),
                                  {"s": self.slot(i, h, m), "f": self.facility_id, "d": d, "a": ist(h, m),
                                   "b": ist(h, m) + timedelta(minutes=slot_minutes), "now": NOW})

    # ids ------------------------------------------------------------------------------------------
    def slot(self, dock_index: int, hour: int, minute: int = 0) -> str:
        return f"SLOT-W{self.n}-D{dock_index + 1}-{hour:02d}{minute:02d}"

    def window(self, hour: int) -> tuple[str, datetime, datetime]:
        return self.facility_id, ist(hour), ist(hour) + timedelta(hours=1)

    def window_kwargs(self, hour: int, minute: int = 0, *, with_end: bool = True) -> dict:
        """facility + start (+ end = start + 1 h, which is the run end for 45-minute loads on a 60-minute grid)."""
        f, a, b = self.window(hour)
        a = ist(hour, minute)
        out = {"facility_id": f, "window_start": a}
        if with_end:
            out["window_end"] = a + timedelta(hours=1)
        return out

    # data -----------------------------------------------------------------------------------------
    def shipments(self, count: int = 1, *, eta_hour: float = 5.5, destination: str | None = None,
                  unload_min: int = 45) -> list[str]:
        rows = []
        for _ in range(count):
            k = next(self._ship)
            rows.append({"sid": f"SHP-W{self.n}-{k:03d}", "k": f"W{self.n}-{k:03d}"})
        eta = ist(int(eta_hour), int((eta_hour % 1) * 60))
        with self.engine.begin() as c:
            for r in rows:
                c.execute(text("""INSERT INTO drivers (driver_id, carrier_id, driver_name, phone, licence_number)
                                  VALUES (:d, :car, :nm, :ph, :lic)"""),
                          {"d": f"DRV-{r['k']}", "car": self.carrier_id, "nm": f"Driver {r['k']}",
                           "ph": f"+91-{r['k']}", "lic": f"LIC-{r['k']}"})
                c.execute(text("""INSERT INTO vehicles (vehicle_id, carrier_id, vehicle_type_code, registration_number,
                                  capacity_kg) VALUES (:v, :car, :vt, :reg, 30000)"""),
                          {"v": f"VEH-{r['k']}", "car": self.carrier_id, "vt": self.vehicle_type,
                           "reg": f"REG-{r['k']}"})
                c.execute(text("""INSERT INTO shipments (shipment_id, order_reference, carrier_id, driver_id, vehicle_id,
                                  origin_name, origin_city, destination_facility_id, customer_name, product_category,
                                  load_weight_kg, required_dock_type, temperature_control_required, priority_code,
                                  planned_departure_ts, actual_departure_ts, original_eta_ts, expected_unload_min,
                                  current_status, created_at, updated_at)
                                  VALUES (:sid, :ref, :car, :d, :v, 'Origin', 'Delhi', :fac, 'Customer X', 'GENERAL',
                                  10000, 'STANDARD', false, 'NORMAL', :dep, :dep, :eta, :unl, 'IN_TRANSIT', :now, :now)"""),
                          {"sid": r["sid"], "ref": f"ORD-{r['k']}", "car": self.carrier_id, "d": f"DRV-{r['k']}",
                           "v": f"VEH-{r['k']}", "fac": destination or self.facility_id,
                           "dep": datetime(2026, 8, 9, 22, 0, tzinfo=IST), "eta": eta, "now": NOW,
                           "unl": unload_min})
                c.execute(text("""INSERT INTO order_checks (shipment_id, checked_at, result, priority_defaulted,
                                  failures, is_current) VALUES (:s, :now, 'VALID', false, '[]'::jsonb, true)"""),
                          {"s": r["sid"], "now": NOW})
        return [r["sid"] for r in rows]

    def invalidate(self, shipment_id: str) -> None:
        with self.engine.begin() as c:
            c.execute(text("UPDATE order_checks SET result = 'INVALID', failures = CAST(:f AS jsonb) "
                           "WHERE shipment_id = :s AND is_current"),
                      {"s": shipment_id, "f": json.dumps([{"code": "DRIVER_MISSING_OR_INACTIVE", "detail": []}])})

    def leave_free(self, hour: int, free: int) -> None:
        """Leave exactly `free` slots open in the window; block the others (they stay real rows)."""
        with self.engine.begin() as c:
            for i in range(free, len(self.dock_ids)):
                c.execute(text("UPDATE appointment_slots SET slot_status = 'BLOCKED', block_reason = 'TEST' "
                               "WHERE slot_id = :s"), {"s": self.slot(i, hour)})

    def set_slot_status(self, dock_index: int, hour: int, status: str, minute: int = 0) -> None:
        with self.engine.begin() as c:
            c.execute(text("UPDATE appointment_slots SET slot_status = :st WHERE slot_id = :s"),
                      {"st": status, "s": self.slot(dock_index, hour, minute)})

    # reads ----------------------------------------------------------------------------------------
    def q(self, sql: str, **params):
        with self.engine.connect() as c:
            return c.execute(text(sql), params).mappings().all()

    def one(self, sql: str, **params):
        rows = self.q(sql, **params)
        assert len(rows) == 1, rows
        return rows[0]

    def count(self, table: str, where: str = "true", **params) -> int:
        return self.q(f"SELECT count(*) AS n FROM {table} WHERE {where}", **params)[0]["n"]

    def claim(self, claim_id: str):
        return self.one("SELECT * FROM capacity_claims WHERE claim_id = CAST(:c AS uuid)", c=claim_id)

    def appt(self, appointment_id: str):
        return self.one("SELECT * FROM appointments WHERE appointment_id = :a", a=appointment_id)


@pytest.fixture
def make_world(cap_engine):
    counter = itertools.count(int(datetime.now().timestamp() * 1000) % 10_000_000)

    def factory(docks: int = 3, hours: range = range(7, 19), slot_minutes: int = 60) -> World:
        return World(cap_engine, next(counter), docks, hours, slot_minutes)

    return factory


@pytest.fixture
def world(make_world) -> World:
    return make_world()


DRIVER_OF = lambda sid: Actor(DRIVER, f"DRV-{sid.split('SHP-')[1]}")  # noqa: E731  (synthetic worlds only)
