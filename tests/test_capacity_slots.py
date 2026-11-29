"""B4.1: slot generator, CLI, and the booking fit report (seeded bookings are flagged, never changed)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, text

from setuhaul.capacity.report import booking_fit_report, format_report
from setuhaul.cli import main as cli_main, migrate, recreate_database
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.orders.checks import run_all_checks
from setuhaul.seed.loader import seed
from setuhaul.slots.generator import generate_slots
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import NOW, ist
from tests.conftest import SEED_CLOCK_START, scratch_url

DAY2 = date(2026, 8, 11)  # World slots live on 2026-08-10


def slots_of(w, day_utc_start, dock_index=0):
    return w.q("""SELECT slot_start_ts, slot_end_ts, slot_status, block_reason FROM appointment_slots
                  WHERE dock_id = :d AND slot_start_ts >= :a AND slot_start_ts < :b ORDER BY slot_start_ts""",
               d=w.dock_ids[dock_index], a=day_utc_start, b=day_utc_start + timedelta(days=1))


@pytest.fixture
def gen(world, cap_engine, clock):
    def run(days=1, settings=None, from_date=DAY2, facility=None):
        with cap_engine.begin() as conn:
            return generate_slots(conn, clock, facility or world.facility_id, from_date, days, settings or Settings())
    return run


@pytest.mark.parametrize("size,per_dock", [(15, 64), (30, 32), (60, 16)])
def test_grid_boundaries(world, gen, size, per_dock):
    res = gen(settings=Settings(slot_minutes_by_facility={world.facility_id: size}))
    assert res == {"created": per_dock * 3, "blocked": 0, "skipped_dock_days": 0}
    rows = slots_of(world, ist(0, day=11))
    assert len(rows) == per_dock
    assert rows[0]["slot_start_ts"] == ist(6, day=11)  # opens 06:00 local
    assert rows[-1]["slot_end_ts"] == ist(22, day=11)  # last slot ends exactly at close
    assert all(a["slot_end_ts"] == b["slot_start_ts"] for a, b in zip(rows, rows[1:]))  # contiguous, no overlap
    assert all(r["slot_end_ts"] - r["slot_start_ts"] == timedelta(minutes=size) and r["slot_status"] == "OPEN" for r in rows)


def test_default_size_comes_from_settings_and_is_validated():
    assert Settings().slot_minutes_for("ANY") == 15
    assert Settings(slot_minutes_default=30, slot_minutes_by_facility={"F": 60}).slot_minutes_for("F") == 60
    assert Settings(slot_minutes_default=30).slot_minutes_for("F") == 30
    for bad in ({"slot_minutes_default": 20}, {"slot_minutes_by_facility": {"F": 45}}):
        with pytest.raises(ValidationError):
            Settings(**bad)


def test_idempotent_and_skips_dock_days_that_already_have_slots(world, gen, cap_engine):
    first = gen(days=2)
    assert first["created"] == 64 * 3 * 2 and first["skipped_dock_days"] == 0
    again = gen(days=2)
    assert again == {"created": 0, "blocked": 0, "skipped_dock_days": 6}
    # the day the world was built on (hourly slots) is left alone: nothing is added next to them
    before = world.count("appointment_slots", "facility_id = :f", f=world.facility_id)
    seedlike = gen(from_date=date(2026, 8, 10))
    assert seedlike == {"created": 0, "blocked": 0, "skipped_dock_days": 3}
    assert world.count("appointment_slots", "facility_id = :f", f=world.facility_id) == before


def test_no_overlap_with_existing_slots_of_a_dock(world, gen):
    gen(days=2)
    overlap = world.q("""SELECT count(*) AS n FROM appointment_slots a JOIN appointment_slots b
                         ON a.dock_id = b.dock_id AND a.slot_id < b.slot_id
                         AND a.slot_start_ts < b.slot_end_ts AND b.slot_start_ts < a.slot_end_ts
                         WHERE a.facility_id = :f""", f=world.facility_id)[0]["n"]
    assert overlap == 0


def test_dock_events_create_blocked_slots(world, gen, cap_engine):
    with cap_engine.begin() as c:
        c.execute(text("""INSERT INTO dock_status_events (dock_event_id, dock_id, event_type, event_start_ts,
                          event_end_ts, reason, created_at) VALUES (:e, :d, 'MAINTENANCE', :a, :b, 'test', :now)"""),
                  {"e": f"DE-G{world.n}", "d": world.dock_ids[0], "a": ist(10, 10, day=11), "b": ist(11, day=11), "now": NOW})
    res = gen(settings=Settings(slot_minutes_default=30))
    blocked = [r for r in slots_of(world, ist(0, day=11)) if r["slot_status"] == "BLOCKED"]
    assert [r["slot_start_ts"] for r in blocked] == [ist(10, day=11), ist(10, 30, day=11)]  # 10:00-10:30 and 10:30-11:00
    assert {r["block_reason"] for r in blocked} == {"DOCK_EVENT"} and res["blocked"] == 2
    assert not [r for r in slots_of(world, ist(0, day=11), 1) if r["slot_status"] == "BLOCKED"]  # other docks unaffected


def test_only_active_docks_get_slots(world, gen, cap_engine):
    with cap_engine.begin() as c:
        c.execute(text("UPDATE docks SET dock_status = 'MAINTENANCE' WHERE dock_id = :d"), {"d": world.dock_ids[2]})
    res = gen(settings=Settings(slot_minutes_default=60))
    assert res["created"] == 16 * 2 and slots_of(world, ist(0, day=11), 2) == []


def test_unknown_facility(cap_engine, clock):
    with cap_engine.begin() as c:
        with pytest.raises(LookupError):
            generate_slots(c, clock, "FAC-NOPE", DAY2, 1)


def test_local_time_in_another_dst_free_zone(cap_engine, clock):
    """Opening hours are LOCAL: a UTC+4 facility's first slot is 06:00 local = 02:00 UTC, independent of the host."""
    with cap_engine.begin() as c:
        c.execute(text("""INSERT INTO facilities (facility_id, facility_name, city, state, timezone, open_time, close_time)
                          VALUES ('FAC-DXB-T', 'Dubai test', 'Dubai', 'Dubai', 'Asia/Dubai', '06:00', '08:00')"""))
        c.execute(text("""INSERT INTO docks (dock_id, facility_id, dock_code, dock_type, supports_refrigerated,
                          max_vehicle_weight_kg) VALUES ('DOCK-DXB-T1', 'FAC-DXB-T', 'D1', 'STANDARD', false, 30000)"""))
        res = generate_slots(c, clock, "FAC-DXB-T", date(2026, 9, 1), 1, Settings(slot_minutes_default=60))
        rows = c.execute(text("SELECT slot_id, slot_start_ts FROM appointment_slots WHERE facility_id = 'FAC-DXB-T' "
                              "ORDER BY slot_start_ts")).all()
    assert res["created"] == 2
    assert rows[0].slot_start_ts == datetime(2026, 9, 1, 2, 0, tzinfo=timezone.utc)
    assert rows[0].slot_id == "SLOT-FAC-DXB-T-D1-20260901-0600"


def test_generated_slots_are_bookable_runs(world, gen, cap_engine, clock, settings):
    """End to end: a generated 15-minute day gives a driver a 4-slot run."""
    from setuhaul import capacity as cap
    from tests.capacity_fixtures import DRIVER_OF
    gen()
    (sid,) = world.shipments()
    start = ist(9, day=11)
    with cap_engine.begin() as c:
        c.execute(text("UPDATE shipments SET original_eta_ts = :e WHERE shipment_id = :s"), {"e": ist(5, day=11), "s": sid})
    r = cap.hold_window(cap_engine, FakeClock(ist(6, day=10)), settings, actor=DRIVER_OF(sid), idempotency_key="gen-1",
                        shipment_id=sid, facility_id=world.facility_id, window_start=start)
    assert r.outcome == "HELD" and r.slot_count == 4 and r.window_end == start + timedelta(hours=1)


# ---- seed fit report ------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def fresh_seed(test_url):
    url = scratch_url(test_url, "setuhaul_fit_test")
    recreate_database(url)
    migrate(url)
    eng = create_engine(url)
    seed(eng, clock=FakeClock(SEED_CLOCK_START))
    run_all_checks(eng, FakeClock(SEED_CLOCK_START))
    yield url, eng
    eng.dispose()
    from setuhaul.cli import drop_database
    drop_database(url)


def dump(eng):
    with eng.connect() as c:
        return {t: c.execute(text(f"SELECT md5(string_agg(t::text, '|' ORDER BY t::text)) FROM {t} t")).scalar()
                for t in ("capacity_claims", "appointments", "appointment_slots", "shipments", "audit_log", "outbox")}


def test_seed_report_flags_the_long_loads_and_changes_nothing(fresh_seed):
    url, eng = fresh_seed
    before = dump(eng)
    with eng.connect() as conn:
        report = booking_fit_report(conn, SEED_CLOCK_START)
    by = {u.shipment_id: u for u in report}
    for sid in ("SHP1005", "SHP1009", "SHP1014"):  # 75 / 70-75 minute loads in 60-minute slots
        assert "UNLOAD_EXCEEDS_SLOT" in by[sid].reasons and by[sid].run_min == 60 and by[sid].required_min > 60, sid
    assert "OVERWEIGHT_FOR_DOCK" in by["SHP1005"].reasons and "DOCK_EVENT_BLOCKS" in by["SHP1005"].reasons
    assert "OVERWEIGHT_FOR_DOCK" in by["SHP1014"].reasons
    assert "SHP1003" not in by  # 45 + 5 fits its 60-minute slot
    assert all(u.status in ("CONFIRMED", "REQUESTED") for u in report)  # SHP1002 is unloading (IN_PROGRESS): not listed
    assert "ETA_TOO_LATE" not in {r for u in report for r in u.reasons}  # time-based reasons are kept apart
    assert dump(eng) == before  # read-only: not one row changed
    assert "SHP1005" in format_report(report)


def test_cli_check_bookings_and_generate_slots(fresh_seed, capsys):
    url, eng = fresh_seed
    before = dump(eng)
    assert cli_main(["check-bookings", "--url", url]) == 0
    out = capsys.readouterr().out
    assert "no longer fit" in out and "SHP1005" in out and "UNLOAD_EXCEEDS_SLOT" in out
    assert dump(eng) == before
    # the seeded day is skipped, a new day is generated (15-minute default), a second run adds nothing
    assert cli_main(["generate-slots", "--facility", "FAC-JAI-01", "--from", "2026-08-04", "--days", "1", "--url", url]) == 0
    assert "'created': 0" in capsys.readouterr().out and dump(eng)["appointment_slots"] == before["appointment_slots"]
    assert cli_main(["generate-slots", "--facility", "all", "--from", "2026-08-05", "--days", "2", "--url", url]) == 0
    first = capsys.readouterr().out
    assert "FAC-GGN-01" in first and "FAC-JAI-01" in first and "'created': 0" not in first
    assert cli_main(["generate-slots", "--facility", "all", "--from", "2026-08-05", "--days", "2", "--url", url]) == 0
    assert "'created': 0" in capsys.readouterr().out
    assert cli_main(["generate-slots", "--url", url]) == 2  # --from is required
    with eng.connect() as c:  # 15-minute grid, 06:00-22:00 Jaipur, 6 active docks, 2 days: 64 * 6 * 2
        n = c.execute(text("SELECT count(*) FROM appointment_slots WHERE facility_id = 'FAC-JAI-01' AND "
                           "slot_start_ts >= '2026-08-05T00:00:00+05:30'")).scalar_one()
    assert n == 64 * 6 * 2
