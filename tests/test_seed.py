import re
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import text

from setuhaul.clock import FakeClock
from setuhaul.seed.loader import SUPPLIED_TABLES, open_snapshot, seed

IST = timezone(timedelta(hours=5, minutes=30))
VIEWS = ["v_latest_eta", "v_slot_availability", "v_inbound_operational_state", "v_current_facility_queue"]
TS_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")


def canon(v):
    """Canonical form so SQLite text/int values and PostgreSQL typed values compare equal."""
    if v is None:
        return None
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).isoformat()
    if isinstance(v, time):
        return v.strftime("%H:%M")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, str) and TS_RE.match(v):
        return datetime.fromisoformat(v).astimezone(timezone.utc).isoformat()
    return v


def _sorted(rows):
    return sorted((tuple(canon(x) for x in r) for r in rows), key=repr)


def test_counts_equal_sqlite(conn):
    sq = open_snapshot()
    try:
        for table in SUPPLIED_TABLES:
            expected = sq.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == expected, table
        assert set(SUPPLIED_TABLES) == {
            r[0] for r in sq.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        sq.close()


def test_every_row_of_every_table_equals_sqlite(conn):
    sq = open_snapshot()
    try:
        for table in SUPPLIED_TABLES:
            cur = sq.execute(f"SELECT * FROM {table}")
            cols = [d[0] for d in cur.description]
            expected = _sorted(tuple(r) for r in cur.fetchall())
            actual = _sorted(conn.execute(text(f"SELECT {', '.join(cols)} FROM {table}")).all())
            assert actual == expected, table
    finally:
        sq.close()


def test_views_equal_sqlite_views(conn):
    sq = open_snapshot()
    try:
        for view in VIEWS:
            cur = sq.execute(f"SELECT * FROM {view}")
            cols = [d[0] for d in cur.description]
            expected = _sorted(tuple(r) for r in cur.fetchall())
            actual = _sorted(conn.execute(text(f"SELECT {', '.join(cols)} FROM {view}")).all())
            assert len(expected) > 0, view
            assert actual == expected, view
    finally:
        sq.close()


def test_type_conversion(conn):
    src_start = "2026-08-04T11:00:00+05:30"
    row = conn.execute(text(
        "SELECT slot_start_ts, slot_end_ts FROM appointment_slots WHERE slot_id='SLOT-GGN-100'"
    )).one()
    assert row.slot_start_ts == datetime.fromisoformat(src_start)
    assert row.slot_start_ts == datetime(2026, 8, 4, 11, 0, tzinfo=IST)
    assert row.slot_end_ts == datetime(2026, 8, 4, 12, 0, tzinfo=IST)
    fac = conn.execute(text("SELECT open_time, close_time FROM facilities WHERE facility_id='FAC-GGN-01'")).one()
    assert (fac.open_time, fac.close_time) == (time(7, 0), time(21, 0))
    rule = conn.execute(text("SELECT effective_from, effective_to FROM facility_rules WHERE rule_id='RULE001'")).one()
    assert rule.effective_from == date(2026, 1, 1) and rule.effective_to is None
    assert conn.execute(text("SELECT pg_typeof(is_current)::text FROM appointments LIMIT 1")).scalar_one() == "boolean"


def test_loader_is_idempotent(engine):
    before = _all_counts(engine)
    counts = seed(engine, clock=FakeClock(datetime(2030, 1, 1, tzinfo=IST)))
    assert all(v == 0 for v in counts.values()), counts
    assert _all_counts(engine) == before


def test_reseed_skips_appointments_that_already_own_claims(conn):
    """The migrate service re-runs the seed on every deploy. A booking made later through the app has its own claim
    (another idempotency key): the loader must skip it, not collide with the active-claim-per-slot index."""
    from setuhaul.seed.loader import load_capacity_claims
    appt = conn.execute(text("SELECT appointment_id FROM capacity_claims WHERE appointment_id IS NOT NULL "
                             "AND idempotency_key LIKE 'seed:%' LIMIT 1")).scalar_one()
    conn.execute(text("UPDATE capacity_claims SET idempotency_key = 'app:regression' WHERE appointment_id = :a"),
                 {"a": appt})
    before = conn.execute(text("SELECT count(*) FROM capacity_claims")).scalar_one()
    assert load_capacity_claims(conn) == 0
    assert conn.execute(text("SELECT count(*) FROM capacity_claims")).scalar_one() == before


def _all_counts(engine):
    with engine.connect() as c:
        return {
            t: c.execute(text(f"SELECT count(*) FROM {t}")).scalar_one()
            for t in [*SUPPLIED_TABLES, "customer_accounts", "capacity_claims"]
        }


def test_derived_rows(conn):
    customers = conn.execute(text("SELECT count(DISTINCT customer_name) FROM shipments")).scalar_one()
    assert conn.execute(text("SELECT count(*) FROM customer_accounts")).scalar_one() == customers
    assert conn.execute(text("SELECT count(*) FROM customer_users")).scalar_one() == 0
    active = conn.execute(text(
        "SELECT count(*) FROM appointments WHERE appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')"
    )).scalar_one()
    assert conn.execute(text("SELECT count(*) FROM capacity_claims")).scalar_one() == active
    assert conn.execute(text("SELECT count(*) FROM price_book")).scalar_one() == 0


def test_seed_stamps_created_at_from_injected_clock(conn):
    stamps = conn.execute(text("SELECT DISTINCT created_at FROM customer_accounts")).scalars().all()
    assert stamps == [datetime(2026, 8, 4, 8, 0, tzinfo=IST)]
