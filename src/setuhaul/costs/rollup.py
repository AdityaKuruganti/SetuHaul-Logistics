"""Cost roll-ups: cost = sum(usage quantity x the price effective at the usage's `occurred_at`).

Prices come only from the versioned `price_book` (one row at most matches a usage row: the table's exclusion
constraint forbids overlapping versions). All arithmetic is Decimal. A usage row with no matching price is
`UNPRICED`: its cost is None (never 0) and it counts in the data-quality figure, unless its unit is listed in
`settings.unpriced_ok_units` (counted units such as tool calls: status `NOT_PRICED`, not a data problem).

Roll-ups by order, component, facility, customer (via customer_accounts) and day (facility-local days; the default
zone for usage with no facility). Infrastructure is NOT metered: `infra_allocation` = monthly bill divided by the
orders active in the period, reported separately as *allocated*.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Callable, Iterable
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, text

from setuhaul.config import Settings, get_settings
from setuhaul.pricing import price_for

LLM_UNITS = frozenset({"LLM_INPUT_TOKENS", "LLM_OUTPUT_TOKENS"})
OPS_MINUTES = "OPS_MINUTES"
INFRA_UNIT = "INFRA_MONTH"
PRICED, UNPRICED, NOT_PRICED = "PRICED", "UNPRICED", "NOT_PRICED"


@dataclass
class PricedUsage:
    id: int
    occurred_at: datetime
    shipment_id: str | None
    thread_id: str | None
    request_id: str | None
    span_id: str | None
    component: str
    unit: str
    quantity: Decimal
    provider: str | None
    model: str | None
    channel: str | None
    facility_id: str | None
    customer_account_id: str | None
    status: str
    cost: Decimal | None
    currency: str | None
    local_day: date
    is_estimate: bool = False  # priced by an assumed (estimate) price row


@dataclass
class GroupTotal:
    cost: Decimal = Decimal(0)  # priced rows only
    estimated_cost: Decimal = Decimal(0)  # the part of `cost` priced by estimate rows (assumed rates)
    rows: int = 0
    unpriced_rows: int = 0
    quantity_by_unit: dict[str, Decimal] = field(default_factory=dict)

    def add(self, row: PricedUsage) -> None:
        self.rows += 1
        self.quantity_by_unit[row.unit] = self.quantity_by_unit.get(row.unit, Decimal(0)) + row.quantity
        if row.status == PRICED and row.cost is not None:
            self.cost += row.cost
            if row.is_estimate:
                self.estimated_cost += row.cost
        elif row.status == UNPRICED:
            self.unpriced_rows += 1


@dataclass
class Rollup:
    total: GroupTotal
    groups: dict[str, GroupTotal]
    currencies: list[str]

    @property
    def data_quality(self) -> dict:
        """`unpriced_rows` is the figure to watch: rows that need a price and have none (their cost is NOT in totals)."""
        return {"unpriced_rows": self.total.unpriced_rows, "rows": self.total.rows}


def cost_of(quantity: Decimal | int | float, unit_price: Decimal, per_quantity: Decimal) -> Decimal:
    return Decimal(str(quantity)) * Decimal(unit_price) / Decimal(per_quantity)


# The chat graph metered tokens as lower-case `llm_input_tokens` / `llm_output_tokens` until 2026-12-06; usage_events is
# append-only, so those rows are read as the price-book units here instead of being rewritten.
_UNIT_SQL = ("CASE WHEN u.unit IN ('llm_input_tokens', 'llm_output_tokens') THEN upper(u.unit) ELSE u.unit END")

_SELECT = """
SELECT u.id, u.occurred_at, u.shipment_id, u.thread_id, u.request_id, u.span_id, u.component,
       {unit} AS unit, u.quantity,
       u.provider, u.model, u.channel, s.destination_facility_id AS facility_id, ca.customer_account_id,
       f.timezone, pb.unit_price, pb.per_quantity, pb.currency, pb.is_estimate
FROM usage_events u
LEFT JOIN shipments s ON s.shipment_id = u.shipment_id
LEFT JOIN facilities f ON f.facility_id = s.destination_facility_id
LEFT JOIN customer_accounts ca ON ca.customer_name = s.customer_name
LEFT JOIN price_book pb ON pb.unit = {unit}
     AND coalesce(pb.provider, '') = coalesce(u.provider, '')
     AND coalesce(pb.model, '') = coalesce(u.model, '')
     AND coalesce(pb.channel, '') = coalesce(u.channel, '')
     AND pb.effective_from <= u.occurred_at AND (pb.effective_to IS NULL OR u.occurred_at < pb.effective_to)
WHERE (CAST(:start AS timestamptz) IS NULL OR u.occurred_at >= :start)
  AND (CAST(:end AS timestamptz) IS NULL OR u.occurred_at < :end)
  AND (CAST(:shipment_id AS text) IS NULL OR u.shipment_id = :shipment_id)
  AND (CAST(:request_id AS text) IS NULL OR u.request_id = :request_id)
  AND (CAST(:request_ids AS text[]) IS NULL OR u.request_id = ANY(CAST(:request_ids AS text[])))
  AND (CAST(:facility_id AS text) IS NULL OR s.destination_facility_id = :facility_id)
  AND (CAST(:customer AS text) IS NULL OR ca.customer_account_id = :customer)
ORDER BY u.occurred_at, u.id
"""


def load_priced_usage(conn: Connection, settings: Settings | None = None, *, start: datetime | None = None,
                      end: datetime | None = None, shipment_id: str | None = None, request_id: str | None = None,
                      facility_id: str | None = None, customer_account_id: str | None = None,
                      request_ids: list[str] | None = None, cost_only: bool = False) -> list[PricedUsage]:
    """`cost_only`: keep only rows whose (normalised) unit is in `settings.cost_units` (the cost paths use it)."""
    settings = settings or get_settings()
    ok_units = set(settings.unpriced_ok_units)
    cost_units = set(settings.cost_units)
    out: list[PricedUsage] = []
    zones: dict[str, ZoneInfo] = {}
    for r in conn.execute(text(_SELECT.replace("{unit}", _UNIT_SQL)), {"start": start, "end": end, "shipment_id": shipment_id,
                                          "request_id": request_id, "request_ids": request_ids, "facility_id": facility_id,
                                          "customer": customer_account_id}).mappings():
        if cost_only and r["unit"] not in cost_units:
            continue
        if r["unit_price"] is not None:
            status, cost = PRICED, cost_of(r["quantity"], r["unit_price"], r["per_quantity"])
        else:
            status, cost = (NOT_PRICED if r["unit"] in ok_units else UNPRICED), None
        tz_name = r["timezone"] or settings.default_timezone
        tz = zones.setdefault(tz_name, ZoneInfo(tz_name))
        out.append(PricedUsage(
            id=r["id"], occurred_at=r["occurred_at"], shipment_id=r["shipment_id"], thread_id=r["thread_id"],
            request_id=r["request_id"], span_id=r["span_id"], component=r["component"], unit=r["unit"],
            quantity=Decimal(r["quantity"]), provider=r["provider"], model=r["model"], channel=r["channel"],
            facility_id=r["facility_id"], customer_account_id=r["customer_account_id"], status=status, cost=cost,
            currency=r["currency"], local_day=r["occurred_at"].astimezone(tz).date(),
            is_estimate=bool(r["is_estimate"])))
    return out


def rollup(rows: Iterable[PricedUsage], key: Callable[[PricedUsage], str | None] | None = None) -> Rollup:
    total = GroupTotal()
    groups: dict[str, GroupTotal] = defaultdict(GroupTotal)
    currencies: set[str] = set()
    for row in rows:
        total.add(row)
        if row.currency:
            currencies.add(row.currency)
        if key is not None:
            groups[str(key(row) or "none")].add(row)
    return Rollup(total, dict(groups), sorted(currencies))


BY_ORDER = lambda r: r.shipment_id  # noqa: E731
BY_COMPONENT = lambda r: r.component  # noqa: E731
BY_FACILITY = lambda r: r.facility_id  # noqa: E731
BY_CUSTOMER = lambda r: r.customer_account_id  # noqa: E731
BY_DAY = lambda r: r.local_day.isoformat()  # noqa: E731
BY_REQUEST = lambda r: r.request_id  # noqa: E731


def by_order(conn, settings=None, **filters) -> Rollup:
    filters.setdefault("cost_only", True)  # cost roll-up: only settings.cost_units count
    return rollup(load_priced_usage(conn, settings, **filters), BY_ORDER)


def by_component(conn, settings=None, **filters) -> Rollup:
    return rollup(load_priced_usage(conn, settings, **filters), BY_COMPONENT)


def by_facility(conn, settings=None, **filters) -> Rollup:
    return rollup(load_priced_usage(conn, settings, **filters), BY_FACILITY)


def by_customer(conn, settings=None, **filters) -> Rollup:
    return rollup(load_priced_usage(conn, settings, **filters), BY_CUSTOMER)


def by_day(conn, settings=None, **filters) -> Rollup:
    return rollup(load_priced_usage(conn, settings, **filters), BY_DAY)


def by_request(conn, settings=None, **filters) -> Rollup:
    return rollup(load_priced_usage(conn, settings, **filters), BY_REQUEST)


def is_llm(row: PricedUsage) -> bool:
    return row.unit in LLM_UNITS


# ------------------------------------------------------------------------------------------------ infrastructure

def active_orders(conn: Connection, start: datetime, end: datetime) -> list[str]:
    """Orders active in [start, end): a usage event or an audit row for the shipment falls in the period."""
    return list(conn.execute(text(
        """SELECT shipment_id FROM (
               SELECT shipment_id FROM usage_events WHERE occurred_at >= :s AND occurred_at < :e
               UNION SELECT shipment_id FROM audit_log WHERE occurred_at >= :s AND occurred_at < :e) x
           WHERE shipment_id IS NOT NULL ORDER BY 1"""), {"s": start, "e": end}).scalars())


def infra_allocation(conn: Connection, start: datetime, end: datetime, settings: Settings | None = None) -> dict:
    """Monthly infra bill for the period divided by the orders active in it. Each calendar month (in the default
    zone) that overlaps the period contributes the INFRA_MONTH price effective at that month's start, prorated by
    the overlap's share of the month. Kept apart from metered cost and shown as *allocated*. No price -> the bill is
    None (unpriced), never 0."""
    settings = settings or get_settings()
    tz = ZoneInfo(settings.default_timezone)
    bill: Decimal | None = None
    currency = None
    estimated = False
    cur = start.astimezone(tz).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    while cur < end:
        nxt = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
        lo, hi = max(start, cur), min(end, nxt)
        if hi > lo:
            price = price_for(conn, INFRA_UNIT, cur)
            if price is not None:
                share = Decimal(str((hi - lo).total_seconds())) / Decimal(str((nxt - cur).total_seconds()))
                part = cost_of(1, price["unit_price"], price["per_quantity"]) * share
                bill = part if bill is None else bill + part
                currency = price["currency"]
                estimated = estimated or bool(price.get("is_estimate"))
        cur = nxt
    orders = active_orders(conn, start, end)
    per_order = (bill / len(orders)) if bill is not None and orders else None
    return {"bill": bill, "orders": len(orders), "per_order": per_order, "currency": currency, "allocated": True,
            "estimated": estimated}
