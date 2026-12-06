"""Costs: real vs estimated. price_book.is_estimate / note, estimated_cost in roll-ups, the infra estimated flag,
the AWS-bill endpoint (PUT /ops/costs/infra-bill/{month}) and `price-book reset`. Fixtures sit far in the future."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text

from setuhaul import cli
from setuhaul.config import Settings
from setuhaul.costs import price_book
from setuhaul.costs import rollup as R
from setuhaul.errors import InputError
from tests.ops_fixtures import *  # noqa: F401,F403
from tests.test_b14a_costs import IST, c, ships, t, use  # noqa: F401
from tests.test_b14a_traces import db_tracing  # noqa: F401

D = Decimal
S = Settings()
USD_CSV = Path(__file__).resolve().parent.parent / "config" / "price_book.usd.csv"


def put_price(c, unit, price, per, *, model=None, provider=None, estimate=False, note=None, frm=t(1, 0), to=None):
    c.execute(text("""INSERT INTO price_book (unit, provider, model, unit_price, per_quantity, currency, effective_from,
                      effective_to, is_estimate, note) VALUES (:u, :p, :m, :up, :pq, 'USD', :f, :t, :e, :n)"""),
              {"u": unit, "p": provider, "m": model, "up": price, "pq": per, "f": frm, "t": to, "e": estimate, "n": note})


# ------------------------------------------------------------------------------------------------ price book columns

def test_csv_columns_is_estimate_and_note(c):
    price_book.reset_from_csv(c, USD_CSV)
    rows = {(p["unit"], p["model"], p["channel"]): p for p in price_book.list_prices(c)}
    assert not any(p["unit"] == "OPS_MINUTES" for p in rows.values())  # ops time is not a cost
    pro = rows[("LLM_INPUT_TOKENS", "amazon.nova-pro-v1:0", None)]
    assert pro["is_estimate"] is False and pro["unit_price"] == D("0.84") and pro["currency"] == "USD"
    assert not any(p["unit"] == "INFRA_MONTH" for p in rows.values())


def test_parse_row_flag_values_and_add_version(c):
    base = {"unit": "API_CALL", "unit_price": "0", "per_quantity": "1", "currency": "USD",
            "effective_from": "2031-01-01T00:00:00+00:00"}
    for raw, want in [("true", True), ("Yes", True), ("1", True), ("", False), ("no", False), ("0", False), (None, False)]:
        assert price_book.parse_row({**base, "is_estimate": raw})["is_estimate"] is want
    with pytest.raises(InputError):
        price_book.parse_row({**base, "is_estimate": "maybe"})
    pid = price_book.add_version(c, unit="API_CALL", unit_price=D("0.1"), per_quantity=D(1), currency="USD",
                                 effective_from=t(1, 0), channel="est-test", is_estimate=True, note="assumed")
    row = next(p for p in price_book.list_prices(c) if p["id"] == pid)
    assert row["is_estimate"] is True and row["note"] == "assumed"


def test_reset_replaces_every_row_and_a_bad_file_deletes_nothing(c, tmp_path):
    put_price(c, "API_CALL", 1, 1, model="old-inr-row")
    deleted, loaded = price_book.reset_from_csv(c, USD_CSV)
    assert deleted >= 1 and loaded == 10
    assert {p["currency"] for p in price_book.list_prices(c)} == {"USD"}
    bad = tmp_path / "bad.csv"
    bad.write_text("unit,unit_price,per_quantity,currency,effective_from\nNOPE,1,1,USD,2031-01-01T00:00:00+00:00\n")
    with pytest.raises(InputError):
        price_book.reset_from_csv(c, bad)
    assert len(price_book.list_prices(c)) == loaded


def test_reset_cli_refuses_without_yes(capsys):
    assert cli.main(["price-book", "reset", str(USD_CSV)]) == 2
    assert "--yes" in capsys.readouterr().out


# ------------------------------------------------------------------------------------------------ roll-up

def test_estimated_cost_is_the_part_priced_by_estimate_rows(c, ships):
    sid = ships[0]["shipment_id"]
    put_price(c, "LLM_INPUT_TOKENS", D("3"), D(1_000_000), provider="op", model="real-m")
    put_price(c, "NOTIFICATION_MESSAGE", D("6"), D(2), estimate=True)
    use(c, t(2, 10), sid, "LLM_INPUT_TOKENS", 1_000_000, component="llm", provider="op", model="real-m")
    use(c, t(2, 10), sid, "NOTIFICATION_MESSAGE", 1, component="ops")
    rows = [u for u in R.load_priced_usage(c, S, start=t(2, 0), end=t(3, 0)) if u.shipment_id == sid]
    ro = R.rollup(rows, R.BY_COMPONENT)
    assert ro.total.cost == D("6") and ro.total.estimated_cost == D("3")
    assert ro.groups["llm"].estimated_cost == D(0) and ro.groups["ops"].estimated_cost == D("3")
    assert [u.is_estimate for u in rows if u.unit == "NOTIFICATION_MESSAGE"] == [True]


def test_infra_estimated_flag(c, ships):
    put_price(c, "INFRA_MONTH", D("31000"), D(1), frm=t(1, 0), to=t(1, 0, month=4), estimate=True)
    use(c, t(1, 10), ships[0]["shipment_id"], "API_CALL", 1)
    assert R.infra_allocation(c, t(1, 0), t(16, 0), S)["estimated"] is True
    c.execute(text("UPDATE price_book SET is_estimate = false WHERE unit = 'INFRA_MONTH'"))
    assert R.infra_allocation(c, t(1, 0), t(16, 0), S)["estimated"] is False


# ------------------------------------------------------------------------------------------------ infra-bill endpoint

def _put(api, month, **body):
    payload = {"amount": "100.50", "currency": "USD", "is_estimate": False, "note": "n", **body}
    return api.client.put(f"/api/ops/costs/infra-bill/{month}", json=payload,
                          headers={"X-CSRF-Token": api.csrf or "", "Idempotency-Key": str(uuid.uuid4())})


def _infra(engine, lo, hi):
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(text(
            "SELECT * FROM price_book WHERE unit = 'INFRA_MONTH' AND effective_from >= :lo AND effective_from < :hi "
            "ORDER BY effective_from"), {"lo": lo, "hi": hi}).mappings()]


@pytest.fixture
def clean_infra(db_tracing):
    def wipe():
        with db_tracing.begin() as conn:
            conn.execute(text("DELETE FROM price_book WHERE unit = 'INFRA_MONTH' AND effective_from >= '2031-01-01'"))
    wipe()
    yield db_tracing
    wipe()


def test_infra_bill_insert_replace_and_flags(clean_infra, make_api):
    lead = make_api("OPS_LEAD")
    assert _put(lead, "2031-05", amount="1234.5", is_estimate=True, note="run-rate").status_code == 200
    (row,) = _infra(clean_infra, datetime(2031, 4, 15, tzinfo=timezone.utc), datetime(2031, 6, 15, tzinfo=timezone.utc))
    assert row["unit_price"] == D("1234.5") and row["is_estimate"] is True and row["note"] == "run-rate"
    ist = IST  # months are cut in the default timezone (Asia/Kolkata, +05:30)
    assert row["effective_from"] == datetime(2031, 5, 1, tzinfo=ist) and row["effective_to"] == datetime(2031, 6, 1, tzinfo=ist)
    assert _put(lead, "2031-05", amount="2000", is_estimate=False, note="actual").status_code == 200  # replace
    (row,) = _infra(clean_infra, datetime(2031, 4, 15, tzinfo=timezone.utc), datetime(2031, 6, 15, tzinfo=timezone.utc))
    assert row["unit_price"] == D("2000") and row["is_estimate"] is False
    with clean_infra.connect() as conn:
        n = conn.execute(text("SELECT count(*) FROM audit_log WHERE action = 'INFRA_BILL_SET'")).scalar_one()
    assert n >= 2


def test_infra_bill_trims_an_open_ended_row(clean_infra, make_api):
    lead = make_api("OPS_LEAD")
    with clean_infra.begin() as conn:
        conn.execute(text("""INSERT INTO price_book (unit, unit_price, per_quantity, currency, effective_from)
                             VALUES ('INFRA_MONTH', 10, 1, 'USD', :f)"""), {"f": datetime(2031, 3, 1, tzinfo=IST)})
    assert _put(lead, "2031-07").status_code == 200
    rows = _infra(clean_infra, datetime(2031, 1, 1, tzinfo=timezone.utc), datetime(2031, 12, 1, tzinfo=timezone.utc))
    assert [r["effective_from"] for r in rows] == [datetime(2031, 3, 1, tzinfo=IST), datetime(2031, 7, 1, tzinfo=IST)]
    assert rows[0]["effective_to"] == datetime(2031, 7, 1, tzinfo=IST)


def test_infra_bill_role_and_input_checks(clean_infra, make_api):
    assert _put(make_api("OPS"), "2031-08").status_code == 403
    assert _put(make_api("OPS", login=False), "2031-08").status_code == 401
    lead = make_api("OPS_LEAD")
    assert _put(lead, "2031-13").status_code == 422
    assert _put(lead, "2031-08", amount="-1").status_code == 422
    assert _infra(clean_infra, datetime(2031, 7, 15, tzinfo=timezone.utc), datetime(2031, 9, 15, tzinfo=timezone.utc)) == []


def test_cost_api_reports_estimated_parts(clean_infra, make_api):
    lead = make_api("OPS_LEAD")
    body = lead.get("/api/ops/costs/summary").json()
    assert "total_cost_estimated" in body["kpis"] and "estimated" in body["infra_allocated"]
    assert "ops_minutes_per_order" not in body["kpis"]
    assert set(body["cost_by_component"]) == {"llm", "aws"}
    for comp in body["cost_by_component"].values():
        assert "estimated_cost" in comp
    assert "total_estimated_cost" in lead.get("/api/ops/costs/orders/SHP1001").json()
    prices = lead.get("/api/ops/costs/prices").json()["prices"]
    assert all("is_estimate" in p and "note" in p for p in prices)



def test_legacy_lowercase_llm_units_are_priced(c, ships):
    """Rows metered before 2026-12-06 used lower-case llm_* units; usage_events is append-only, so the rollup maps them."""
    sid = ships[0]["shipment_id"]
    put_price(c, "LLM_INPUT_TOKENS", D(1), D(1_000_000), provider="bedrock", model="legacy-m")
    use(c, t(2, 10), sid, "llm_input_tokens", 2_000_000, component="llm", provider="bedrock", model="legacy-m")
    rows = [u for u in R.load_priced_usage(c, S, start=t(2, 0), end=t(3, 0)) if u.model == "legacy-m"]
    assert len(rows) == 1 and rows[0].unit == "LLM_INPUT_TOKENS" and R.is_llm(rows[0])
    assert rows[0].cost == D(2) and not rows[0].is_estimate


# ------------------------------------------------------------------------------------------------ cost = LLM + AWS only

def test_non_cost_units_are_left_out_of_cost_rollups(c, ships):
    sid = ships[0]["shipment_id"]
    put_price(c, "LLM_INPUT_TOKENS", D(2), D(1_000_000), provider="op", model="cu-m")
    put_price(c, "OPS_MINUTES", D("6"), D(60))
    use(c, t(2, 10), sid, "LLM_INPUT_TOKENS", 1_000_000, component="llm", provider="op", model="cu-m")
    use(c, t(2, 10), sid, "OPS_MINUTES", 600, component="ops_console")
    use(c, t(2, 10), sid, "API_CALL", 3, component="api", channel="zz-unpriced")  # no price: would be UNPRICED
    kw = dict(start=t(2, 0), end=t(3, 0), shipment_id=sid)
    everything = R.rollup(R.load_priced_usage(c, S, **kw), R.BY_COMPONENT)
    assert everything.total.cost == D(2) + D(60) and everything.total.unpriced_rows == 1
    only = R.rollup(R.load_priced_usage(c, S, cost_only=True, **kw), R.BY_COMPONENT)
    assert only.total.cost == D(2) and only.total.unpriced_rows == 0 and set(only.groups) == {"llm"}
    assert R.by_order(c, S, **kw).groups[sid].cost == D(2)
    assert R.load_priced_usage(c, Settings(cost_units=["OPS_MINUTES"]), cost_only=True, **kw)[0].unit == "OPS_MINUTES"


def test_summary_cost_per_order_is_llm_plus_infra_over_orders(clean_infra, make_api):
    lead = make_api("OPS_LEAD")
    year = 2040 + uuid.uuid4().int % 50  # a window no other run has used
    at = datetime(year, 5, 10, 11, 0, tzinfo=IST)
    model = f"cpo-{uuid.uuid4().hex[:6]}"
    with clean_infra.begin() as conn:
        a, b = conn.execute(text("SELECT shipment_id FROM shipments ORDER BY 1 LIMIT 2")).scalars().all()
        put_price(conn, "LLM_INPUT_TOKENS", D(2), D(1_000_000), provider="op", model=model, frm=datetime(2030, 1, 1, tzinfo=IST))
        use(conn, at, a, "LLM_INPUT_TOKENS", 1_000_000, provider="op", model=model)  # 2
        use(conn, at, b, "LLM_INPUT_TOKENS", 2_000_000, provider="op", model=model)  # 4
        use(conn, at, b, "OPS_MINUTES", 600, component="ops_console")  # not a cost
        use(conn, at, b, "API_CALL", 1, component="api", channel="zz-unpriced")  # unpriced, but not a cost unit
    try:
        assert _put(lead, f"{year}-05", amount="3100", is_estimate=True).status_code == 200
        q = f"start={datetime(year, 5, 1, tzinfo=IST).isoformat()}&end={datetime(year, 6, 1, tzinfo=IST).isoformat()}"
        body = lead.get("/api/ops/costs/summary?" + q.replace("+", "%2B")).json()
        k = body["kpis"]
        assert k["orders"] == 2 and D(k["llm_cost"]) == D(6) and D(k["aws_cost"]) == D(3100)
        assert D(k["cost_per_order"]) == D(3106) / 2 and D(k["cost_per_order_llm"]) == D(3)
        assert D(k["cost_per_order_aws"]) == D(1550) and D(k["total_cost"]) == D(3106)
        assert k["aws_estimated"] is True and D(k["total_cost_estimated"]) == D(3100)  # estimate only from infra
        assert D(k["llm_cost_estimated"]) == 0 and "ops_minutes_per_order" not in k
        assert D(k["llm_share"]) == D(6) / D(3106)
        comp = body["cost_by_component"]
        assert set(comp) == {"llm", "aws"} and D(comp["llm"]["cost"]) == D(6) and D(comp["aws"]["cost"]) == D(3100)
        assert D(comp["aws"]["estimated_cost"]) == D(3100) and D(comp["llm"]["estimated_cost"]) == 0
        top = body["most_expensive_orders"][0]
        assert top["shipment_id"] == b and D(top["llm_cost"]) == D(4) and D(top["aws_cost"]) == D(1550)
        assert D(top["cost"]) == D(1554) and top["aws_estimated"] is True and D(top["estimated_cost"]) == D(1550)
        assert body["data_quality"]["unpriced_rows"] == 0
        assert _put(lead, f"{year}-05", amount="3100", is_estimate=False).status_code == 200
        k = lead.get("/api/ops/costs/summary?" + q.replace("+", "%2B")).json()["kpis"]
        assert k["aws_estimated"] is False and D(k["total_cost_estimated"]) == 0
        oc = lead.get(f"/api/ops/costs/orders/{b}").json()
        assert {u["unit"] for u in oc["usage"]} == {"LLM_INPUT_TOKENS"} and oc["unpriced_rows"] == 0
        assert "aws_share" in oc
    finally:
        with clean_infra.begin() as conn:
            conn.execute(text("DELETE FROM price_book WHERE model = :m"), {"m": model})
