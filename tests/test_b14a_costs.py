"""B14a: cost roll-ups, price book, infra allocation, effectiveness metrics, budget alerts, retention.

Fixtures live far in the future (2031) so they never mix with seeded 2026 data; every test that can runs in a
rolled-back transaction.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from setuhaul import db
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.errors import InputError
from setuhaul.cli import database_name, drop_database, migrate, recreate_database
from setuhaul.costs import metrics, price_book
from setuhaul.costs import rollup as R
from setuhaul.ledger import write_audit
from setuhaul.metering import record_usage
from setuhaul.seed.loader import seed
from setuhaul.sweeper import run_once
from setuhaul.traces import queries as Q
from tests.conftest import SEED_CLOCK_START, scratch_url
from tests.ops_fixtures import ops_engine, zero_double_bookings  # noqa: F401  (a seeded scratch database)

IST = timezone(timedelta(hours=5, minutes=30))
UTC = timezone.utc
D = Decimal
S = Settings()


def t(day: int, hour: int, minute: int = 0, month: int = 3) -> datetime:
    return datetime(2031, month, day, hour, minute, tzinfo=IST)


@pytest.fixture
def c(ops_engine):
    conn = ops_engine.connect()
    trans = conn.begin()
    try:
        yield conn
    finally:
        trans.rollback()
        conn.close()


@pytest.fixture
def ships(c):
    rows = c.execute(text("""SELECT s.shipment_id, s.destination_facility_id AS fac, s.customer_name FROM shipments s
                             WHERE s.current_status <> 'CANCELLED' ORDER BY s.shipment_id LIMIT 4""")).mappings().all()
    assert len(rows) == 4
    return rows


def price(c, unit, unit_price, per, *, model=None, provider=None, channel=None, frm=t(1, 0, month=1), to=None):
    c.execute(text("""INSERT INTO price_book (unit, provider, model, channel, unit_price, per_quantity, currency,
                      effective_from, effective_to) VALUES (:u, :p, :m, :c, :up, :pq, 'INR', :f, :t)"""),
              {"u": unit, "p": provider, "m": model, "c": channel, "up": unit_price, "pq": per, "f": frm, "t": to})


def use(c, at, sid, unit, qty, *, component="agent", provider=None, model=None, channel=None, attrs=None):
    return record_usage(c, FakeClock(at), component=component, unit=unit, quantity=qty, shipment_id=sid,
                        provider=provider, model=model, channel=channel, attributes=attrs)


# ------------------------------------------------------------------------------------------------ price book + cost

def test_exact_rollup_by_order_component_facility_customer_and_local_day(c, ships):
    a, b = ships[0], ships[1]
    price(c, "LLM_INPUT_TOKENS", D("3.00"), D(1_000_000), provider="op", model="t-m1")
    price(c, "LLM_OUTPUT_TOKENS", D("15.00"), D(1_000_000), provider="op", model="t-m1")
    price(c, "NOTIFICATION_MESSAGE", D("0.25"), D(1), channel="SMS")
    ca = c.execute(text("SELECT customer_account_id FROM customer_accounts WHERE customer_name = :n"),
                   {"n": a["customer_name"]}).scalar_one()
    use(c, t(1, 10), a["shipment_id"], "LLM_INPUT_TOKENS", 1_200_000, provider="op", model="t-m1")
    use(c, t(1, 10), a["shipment_id"], "LLM_OUTPUT_TOKENS", 300_000, provider="op", model="t-m1")
    for _ in range(4):
        use(c, t(1, 11), a["shipment_id"], "NOTIFICATION_MESSAGE", 1, component="notify", channel="SMS")
    use(c, t(2, 0, 30), b["shipment_id"], "LLM_INPUT_TOKENS", 100_000, provider="op", model="t-m1")  # local day 03-02
    rows = R.load_priced_usage(c, S, start=t(1, 0), end=t(3, 0))
    mine = [u for u in rows if u.shipment_id in (a["shipment_id"], b["shipment_id"])]
    ro = R.rollup(mine, R.BY_ORDER)
    assert ro.groups[a["shipment_id"]].cost == D("9.1")  # 3.6 + 4.5 + 4 x 0.25, exact
    assert ro.groups[b["shipment_id"]].cost == D("0.3")
    assert ro.total.cost == D("9.4") and ro.total.unpriced_rows == 0
    comp = R.rollup(mine, R.BY_COMPONENT).groups
    assert comp["agent"].cost == D("8.4") and comp["notify"].cost == D("1.00")
    days = R.rollup(mine, R.BY_DAY).groups
    assert days["2031-03-01"].cost == D("9.1") and days["2031-03-02"].cost == D("0.3")
    cust = R.rollup([u for u in mine if u.shipment_id == a["shipment_id"]], R.BY_CUSTOMER).groups
    assert cust[ca].cost == D("9.1")
    fac = R.rollup(mine, R.BY_FACILITY).groups
    assert sum(g.cost for g in fac.values()) == D("9.4")


def test_price_change_applies_only_from_its_effective_date(c, ships):
    sid = ships[0]["shipment_id"]
    price(c, "LLM_INPUT_TOKENS", D("3.00"), D(1_000_000), provider="op", model="t-m2", to=None)
    use(c, t(1, 11, 59), sid, "LLM_INPUT_TOKENS", 1_000_000, provider="op", model="t-m2")
    use(c, t(1, 12, 0), sid, "LLM_INPUT_TOKENS", 1_000_000, provider="op", model="t-m2")
    before = {u.occurred_at: u.cost for u in R.load_priced_usage(c, S, start=t(1, 0), end=t(2, 0)) if u.model == "t-m2"}
    price_book.add_version(c, unit="LLM_INPUT_TOKENS", unit_price=D("4.00"), per_quantity=D(1_000_000), currency="INR",
                           effective_from=t(1, 12, 0), provider="op", model="t-m2")
    after = {u.occurred_at: u.cost for u in R.load_priced_usage(c, S, start=t(1, 0), end=t(2, 0)) if u.model == "t-m2"}
    assert before[t(1, 11, 59)] == D("3") == after[t(1, 11, 59)]  # old usage keeps the old price
    assert before[t(1, 12, 0)] == D("3") and after[t(1, 12, 0)] == D("4")  # new price from its instant only
    with pytest.raises(InputError):  # a version may not start before the open version did
        price_book.add_version(c, unit="LLM_INPUT_TOKENS", unit_price=D("1"), per_quantity=D(1), currency="INR",
                               effective_from=t(1, 1, 0), provider="op", model="t-m2")


def test_missing_price_is_unpriced_never_zero_and_counted(c, ships):
    sid = ships[0]["shipment_id"]
    price(c, "LLM_INPUT_TOKENS", D("3.00"), D(1_000_000), provider="op", model="t-m3")
    use(c, t(1, 10), sid, "LLM_INPUT_TOKENS", 1_000_000, provider="op", model="t-m3")
    use(c, t(1, 10), sid, "LLM_INPUT_TOKENS", 1_000_000, provider="op", model="t-unknown")  # no price row
    use(c, t(1, 10), sid, "tool_call", 1, component="agent_tool")  # counted, never priced: not a data problem
    rows = [u for u in R.load_priced_usage(c, S, start=t(1, 0), end=t(2, 0)) if u.shipment_id == sid]
    by = {(u.unit, u.model): u for u in rows}
    unknown = by[("LLM_INPUT_TOKENS", "t-unknown")]
    assert unknown.status == R.UNPRICED and unknown.cost is None
    assert by[("tool_call", None)].status == R.NOT_PRICED and by[("tool_call", None)].cost is None
    ro = R.rollup(rows, R.BY_ORDER)
    assert ro.total.cost == D("3") and ro.total.unpriced_rows == 1 and ro.data_quality == {"unpriced_rows": 1, "rows": 3}


def test_infra_is_allocated_per_active_order_and_prorated(c, ships):
    price(c, "INFRA_MONTH", D("31000.00"), D(1))
    for i, s in enumerate(ships[:3]):
        use(c, t(1 + i, 10), s["shipment_id"], "API_CALL", 1)
    # 1 March 2031 (31 days) .. 16 March: 15 of 31 days of a 31,000 bill = 15,000, over 3 active orders
    alloc = R.infra_allocation(c, t(1, 0), t(16, 0), S)
    assert alloc["bill"] == D("15000") and alloc["orders"] == 3 and alloc["per_order"] == D("5000")
    assert alloc["allocated"] is True
    no_price = R.infra_allocation(c, t(1, 0, month=7), t(2, 0, month=7), S)  # a month with no usage and a price: orders 0
    assert no_price["per_order"] is None


def test_price_book_loads_from_a_data_file_and_rejects_overlap(c):
    csv = Path(__file__).resolve().parent.parent / "config" / "price_book.example.csv"
    n = price_book.load_csv(c, csv)
    assert n >= 8
    units = {p["unit"] for p in price_book.list_prices(c)}
    assert {"LLM_INPUT_TOKENS", "LLM_OUTPUT_TOKENS", "NOTIFICATION_MESSAGE", "OPS_MINUTES", "INFRA_MONTH"} <= units
    c.execute(text("SAVEPOINT sp"))
    with pytest.raises(DBAPIError) as err:
        price_book.load_csv(c, csv)
    assert db.sqlstate(err.value) == db.EXCLUSION_VIOLATION
    c.execute(text("ROLLBACK TO SAVEPOINT sp"))


# ------------------------------------------------------------------------------------------------ metrics

def audit(c, at, action, sid):
    write_audit(c, FakeClock(at), action=action, entity_type="shipment", entity_id=sid, shipment_id=sid,
                actor_type="SYSTEM")


def escalate(c, at, sid, code="E4", resolved=None):
    c.execute(text("""INSERT INTO escalations (shipment_id, trigger_code, handoff, opened_at, resolved_at, status)
                      VALUES (:s, :c, '{}'::jsonb, :o, :r, CASE WHEN CAST(:r AS timestamptz) IS NULL THEN 'OPEN' ELSE 'RESOLVED' END)"""),
              {"s": sid, "c": code, "o": at, "r": resolved})


WIN = (t(1, 0, month=3), t(1, 0, month=4))


def exception_fixture(c, ships):
    a, b = ships[0]["shipment_id"], ships[1]["shipment_id"]
    audit(c, t(5, 9), "ETA_DECLARED", a)
    audit(c, t(5, 9, 14), "BOOKING_CONFIRMED", a)  # resolved without an escalation after 14 min
    audit(c, t(6, 9), "ETA_DECLARED", b)
    escalate(c, t(6, 9, 5), b)
    audit(c, t(6, 9, 40), "ESCALATION_RESOLVED", b)
    return a, b


def test_metric_automation_rate(c, ships):
    exception_fixture(c, ships)
    m = metrics.automation_rate(c, *WIN, settings=S)
    assert m == {"resolved": 2, "without_escalation": 1, "rate": D(1) / 2}


def test_metric_escalation_rate_and_reasons(c, ships):
    exception_fixture(c, ships)
    m = metrics.escalation_rate(c, *WIN)
    assert m["escalations"] == 1 and m["orders"] == 2 and m["per_100_orders"] == D(50) and m["by_trigger"] == {"E4": 1}


def test_metric_ops_minutes_per_order(c, ships):
    a, b = exception_fixture(c, ships)
    use(c, t(5, 10), a, "OPS_MINUTES", 30, component="ops_console")
    use(c, t(6, 10), b, "OPS_MINUTES", 10, component="ops_console")
    m = metrics.ops_minutes_per_order(c, *WIN, settings=S)
    assert m["ops_minutes"] == D(40) and m["orders"] == 2 and m["per_order"] == D(20)


def test_metric_time_to_confirm(c):
    ids = c.execute(text("SELECT claim_id::text FROM capacity_claims WHERE run_index = 0 AND status = 'CONFIRMED' "
                         "ORDER BY claim_id LIMIT 2")).scalars().all()
    assert len(ids) == 2
    for cid, (req, conf) in zip(ids, [(t(5, 9), t(5, 9, 10)), (t(5, 10), t(5, 10, 40))]):
        c.execute(text("UPDATE capacity_claims SET requested_at = :r, confirmed_at = :c WHERE claim_id = CAST(:i AS uuid)"),
                  {"r": req, "c": conf, "i": cid})
    m = metrics.time_to_confirm(c, *WIN, settings=S)
    assert m["count"] == 2 and m["over_threshold"] == 1 and m["p50_min"] == 25.0 and m["threshold_min"] == 30


def test_metric_llm_cost_per_resolved_exception(c, ships):
    a, b = exception_fixture(c, ships)
    price(c, "LLM_INPUT_TOKENS", D("3.00"), D(1_000_000), provider="op", model="t-m4")
    use(c, t(5, 9, 1), a, "LLM_INPUT_TOKENS", 1_000_000, provider="op", model="t-m4")
    m = metrics.llm_cost_per_resolved_exception(c, *WIN, settings=S)
    assert m["llm_cost"] == D(3) and m["resolved"] == 2 and m["per_resolved"] == D("1.5") and m["unpriced_rows"] == 0


def span_row(c, at, component, operation, attrs=None, kind="chat", n=[0]):
    n[0] += 1
    c.execute(text("""INSERT INTO trace_spans (trace_id, span_id, component, operation, name, category, started_at,
                      duration_ms, self_ms, status, is_root, kind, attributes)
                      VALUES (:t, :s, :c, :o, :n, 'app', :a, 10, 10, 'OK', false, :k, CAST(:at AS jsonb))"""),
              {"t": f"{n[0]:032x}", "s": f"{n[0]:016x}", "c": component, "o": operation, "n": f"{component}.{operation}",
               "a": at, "k": kind, "at": json.dumps(attrs or {})})


def test_metric_guard_block_rate(c):
    for _ in range(4):
        span_row(c, t(5, 9), "graph", "run")
    span_row(c, t(5, 9), "tool_guard", "check", {"outcome": "BLOCKED"})
    span_row(c, t(5, 9), "output_guard", "check", {"guard_outcome": "BLOCKED"})
    span_row(c, t(5, 9), "output_guard", "check", {"outcome": "PASSED"})
    m = metrics.guard_block_rate(c, *WIN, settings=S)
    assert m == {"graph_runs": 4, "blocks": 2, "per_100_runs": D(50)}


def test_metric_safety_violations_are_zero_and_priority_policy_is_detected(c, ships):
    assert metrics.safety_violations(c, S)["double_bookings"] == 0
    assert metrics.safety_violations(c, S)["priority_policy_violations"] == 0
    sid = ships[0]["shipment_id"]
    c.execute(text("UPDATE order_checks SET priority_defaulted = true WHERE shipment_id = :s AND is_current"), {"s": sid})
    audit(c, t(5, 9), "CLAIM_CANCELLED_PRIORITY_RESCHEDULE", sid)  # a priority-defaulted booking was moved
    m = metrics.safety_violations(c, S)
    assert m["priority_policy_violations"] == 1 and m["moved_while_priority_defaulted"] == [sid]
    audit(c, t(5, 10), "CLAIM_CANCELLED_PRIORITY_RESCHEDULE", sid)  # and moved twice on one day
    assert metrics.safety_violations(c, S)["moved_too_often"] == [sid]


def facility_event(c, sid, fac, etype, at, *, late=False):
    c.execute(text("""INSERT INTO facility_events (shipment_id, facility_id, event_type, event_ts, recorded_at, source,
                      recorded_by, is_late_entry, late_reason) VALUES (:s, :f, :e, :t, :t, 'FACILITY_STAFF', 'test',
                      :l, CASE WHEN :l THEN 'test' END)"""), {"s": sid, "f": fac, "e": etype, "t": at, "l": late})


def test_metric_on_time_arrival(c):
    claims = c.execute(text("""SELECT shipment_id, facility_id, window_start FROM capacity_claims
                               WHERE run_index = 0 AND status IN ('CONFIRMED','IN_PROGRESS','COMPLETED')
                               ORDER BY claim_id LIMIT 2""")).mappings().all()
    assert len(claims) == 2
    wide = (datetime(2020, 1, 1, tzinfo=UTC), datetime(2040, 1, 1, tzinfo=UTC))
    # start from a clean record for these two shipments, then add gate-ins at +10 min (on time) and +40 min (late)
    c.execute(text("DELETE FROM facility_events WHERE shipment_id = ANY(:s)"), {"s": [x["shipment_id"] for x in claims]})
    fresh, base = claims, metrics.on_time_arrival(c, *wide, settings=S)
    facility_event(c, fresh[0]["shipment_id"], fresh[0]["facility_id"], "GATE_IN", fresh[0]["window_start"] + timedelta(minutes=10))
    facility_event(c, fresh[1]["shipment_id"], fresh[1]["facility_id"], "GATE_IN", fresh[1]["window_start"] + timedelta(minutes=40))
    m = metrics.on_time_arrival(c, *wide, settings=S)
    assert m["arrivals"] - base["arrivals"] == 2 and m["on_time"] - base["on_time"] == 1


def test_metric_detention_minutes(c, ships):
    a, b = ships[0], ships[1]
    facility_event(c, a["shipment_id"], a["fac"], "GATE_IN", t(5, 9))
    facility_event(c, a["shipment_id"], a["fac"], "DOCK_IN", t(5, 9, 50))  # 50 min wait, 30 allowed -> 20
    facility_event(c, b["shipment_id"], b["fac"], "GATE_IN", t(5, 10))
    facility_event(c, b["shipment_id"], b["fac"], "DOCK_IN", t(5, 10, 20))  # within the threshold
    m = metrics.detention_minutes(c, *WIN, settings=S)
    assert m["trucks"] == 2 and m["detention_minutes"] == D(20) and m["trucks_over_threshold"] == 1


def test_metric_driver_staff_gaps_and_late_entries(c, ships):
    a, b = ships[0], ships[1]
    facility_event(c, a["shipment_id"], a["fac"], "GATE_IN", t(5, 10), late=True)
    facility_event(c, b["shipment_id"], b["fac"], "GATE_IN", t(5, 11))
    for s, rep, k in ((a, t(5, 10, 20), "k1"), (b, t(5, 11, 5), "k2")):  # 20 min apart (gap) and 5 min (fine)
        drv = c.execute(text("SELECT driver_id FROM shipments WHERE shipment_id = :s"), {"s": s["shipment_id"]}).scalar_one()
        c.execute(text("""INSERT INTO driver_facility_reports (shipment_id, driver_id, facility_id, report_type, reported_ts,
                          received_at, idempotency_key) VALUES (:s, :d, :f, 'GATE_IN', :r, :r, :k)"""),
                  {"s": s["shipment_id"], "d": drv, "f": s["fac"], "r": rep, "k": f"b14-{k}-{s['shipment_id']}"})
    m = metrics.driver_staff_gaps_and_late_entries(c, *WIN, settings=S)
    assert m["late_entries"].get(a["fac"]) == 1
    assert sum(m["driver_staff_gaps"].values()) == 1


def test_metric_notification_failure_rate(c, ships):
    sid = ships[0]["shipment_id"]
    for i in range(4):
        use(c, t(5, 9, i), sid, "NOTIFICATION_MESSAGE", 1, component="notify", channel="SMS",
            attrs={"status": "FAILED"} if i == 0 else {"status": "SENT"})
    use(c, t(5, 9), sid, "NOTIFICATION_MESSAGE", 1, component="notify", channel="PUSH", attrs={"status": "SENT"})
    m = metrics.notification_failure_rate(c, *WIN)
    assert m["sent"] == 5 and m["failed"] == 1 and m["by_channel"]["SMS"]["rate"] == D(1) / 4
    assert m["by_channel"]["PUSH"]["failed"] == 0


# ------------------------------------------------------------------------------------------------ retention

def test_retention_deletes_only_old_spans_and_usage(c, ships):
    now = t(1, 0, month=6)
    span_row(c, now - timedelta(days=31), "capacity", "old")
    span_row(c, now - timedelta(days=29), "capacity", "young")
    sid = ships[0]["shipment_id"]
    use(c, now - timedelta(days=30 * 14), sid, "API_CALL", 1)
    use(c, now - timedelta(days=30 * 12), sid, "API_CALL", 1)
    c.execute(text("SAVEPOINT sp"))
    with pytest.raises(DBAPIError):  # usage stays append-only outside the retention job
        c.execute(text("DELETE FROM usage_events WHERE occurred_at < :t"), {"t": now})
    c.execute(text("ROLLBACK TO SAVEPOINT sp"))
    assert Q.prune_spans(c, now, S) >= 1
    left = c.execute(text("SELECT operation FROM trace_spans WHERE operation IN ('old','young')")).scalars().all()
    assert left == ["young"]
    assert Q.prune_usage(c, now, S) >= 1
    ages = c.execute(text("SELECT count(*) FROM usage_events WHERE shipment_id = :s AND occurred_at = :t"),
                     {"s": sid, "t": now - timedelta(days=30 * 12)}).scalar_one()
    assert ages == 1  # the 12-month-old row is inside the 13-month retention
    with pytest.raises(DBAPIError):
        c.execute(text("UPDATE usage_events SET quantity = 5 WHERE shipment_id = :s"), {"s": sid})


# ------------------------------------------------------------------------------------------------ budget alerts

@pytest.fixture(scope="module")
def budget_engine(request):
    from tests.conftest import SEED_CLOCK_START  # noqa: F811
    from setuhaul.config import get_settings
    from setuhaul.orders.checks import run_all_checks

    base = get_settings().test_database_url
    url = scratch_url(base, f"{database_name(base)}_budget_test")
    recreate_database(url)
    migrate(url)
    eng = create_engine(url, pool_size=5, max_overflow=5)
    seed(eng, clock=FakeClock(SEED_CLOCK_START))
    run_all_checks(eng, FakeClock(SEED_CLOCK_START))
    yield eng
    eng.dispose()
    drop_database(url)


def _alerts(eng, kind):
    with eng.connect() as conn:
        return [dict(r) for r in conn.execute(text("SELECT * FROM ops_alerts WHERE alert_type = :t ORDER BY alert_id"),
                                              {"t": kind}).mappings()]


def test_budget_alerts_fire_once_per_day_and_per_order_and_stay_off_without_a_threshold(budget_engine):
    eng = budget_engine
    day = datetime(2032, 5, 10, 11, 0, tzinfo=IST)
    with eng.begin() as conn:
        sids = conn.execute(text("SELECT shipment_id FROM shipments ORDER BY 1 LIMIT 2")).scalars().all()
        price(conn, "LLM_INPUT_TOKENS", D("3.00"), D(1_000_000), provider="op", model="bm", frm=datetime(2030, 1, 1, tzinfo=UTC))
        use(conn, day, sids[0], "LLM_INPUT_TOKENS", 1_000_000, provider="op", model="bm")  # 3.00
        use(conn, day, sids[1], "LLM_INPUT_TOKENS", 500_000, provider="op", model="bm")  # 1.50
        price(conn, "OPS_MINUTES", D("600"), D(60), frm=datetime(2030, 1, 1, tzinfo=UTC))
        use(conn, day, sids[1], "OPS_MINUTES", 60)  # 600 of ops time: not a cost, must not trigger ORDER_COST_HIGH
    clock = FakeClock(day + timedelta(hours=3))
    off = Settings()  # no thresholds set: the alerts are off
    run_once(eng, clock, off, jobs=["budget_alerts"])
    assert _alerts(eng, "BUDGET_DAILY_LLM") == [] and _alerts(eng, "ORDER_COST_HIGH") == []

    on = Settings(budget_daily_llm=D("4.00"), budget_cost_per_order=D("2.50"))
    for _ in range(3):  # idempotent: the sweeper runs every 30 s
        run_once(eng, clock, on, jobs=["budget_alerts"])
    daily = _alerts(eng, "BUDGET_DAILY_LLM")
    assert len(daily) == 1 and daily[0]["facility_id"] is None and daily[0]["dedupe_key"] == "BUDGET_DAILY_LLM:2032-05-10"
    assert daily[0]["details"]["spend"] == "4.50"
    high = [a for a in _alerts(eng, "ORDER_COST_HIGH") if a["shipment_id"] in sids]
    assert [a["shipment_id"] for a in high] == [sids[0]]  # 3.00 > 2.50; 1.50 is not
    with eng.connect() as conn:
        n_outbox = conn.execute(text("SELECT count(*) FROM outbox WHERE event_type = 'OPS_ALERT_RAISED' "
                                     "AND payload->>'alert_type' = 'BUDGET_DAILY_LLM'")).scalar_one()
    assert n_outbox == 0  # Q12: OPS_ALERT_* is internal, not enqueued
    # a different day with spend over budget raises its own alert
    with eng.begin() as conn:
        use(conn, day + timedelta(days=1), sids[1], "LLM_INPUT_TOKENS", 2_000_000, provider="op", model="bm")  # 6.00
    run_once(eng, FakeClock(day + timedelta(days=1, hours=3)), on, jobs=["budget_alerts"])
    assert len(_alerts(eng, "BUDGET_DAILY_LLM")) == 2
    # a spend under budget raises nothing
    quiet = Settings(budget_daily_llm=D("100"))
    run_once(eng, FakeClock(day + timedelta(days=2)), quiet, jobs=["budget_alerts"])
    assert len(_alerts(eng, "BUDGET_DAILY_LLM")) == 2
