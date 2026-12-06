"""Budget alerts, run by the sweeper (job `budget_alerts`). Thresholds are configuration the client sets
(`budget_daily_llm`, `budget_cost_per_order`); with no threshold the alert is off.

* BUDGET_DAILY_LLM: the day's LLM cost (priced LLM_* usage, facility-local day in the default zone) is over the
  budget -> one `ops_alerts` row per day (dedupe key `BUDGET_DAILY_LLM:<date>`), with audit + outbox event
  `OPS_ALERT_RAISED`. Once raised for a day it is never raised again for that day, even if ops cleared it.
* ORDER_COST_HIGH: an order's metered cost (all priced usage, infra not included) is over the budget -> one alert
  per order (dedupe key `ORDER_COST_HIGH:<shipment_id>`).
Unpriced usage is not counted as 0 and not as cost: it simply cannot trigger an alert (it shows as unpriced).
Alert details hold codes and numbers only.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, text

from setuhaul.clock import Clock
from setuhaul.config import Settings
from setuhaul.costs import rollup as R
from setuhaul.sweeper.alerts import AlertSpec, reconcile
from setuhaul.sweeper.runner import SweepReport


def _ever_raised(engine: Engine, key: str) -> bool:
    with engine.connect() as c:
        return bool(c.execute(text("SELECT 1 FROM ops_alerts WHERE dedupe_key = :k OR dedupe_key LIKE :p LIMIT 1"),
                              {"k": key, "p": key + "#cleared:%"}).first())


def daily_llm_spec(engine: Engine, clock: Clock, settings: Settings) -> AlertSpec | None:
    budget = settings.budget_daily_llm
    if budget is None:
        return None
    tz = ZoneInfo(settings.default_timezone)
    now = clock.now().astimezone(tz)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    with engine.connect() as c:
        rows = [u for u in R.load_priced_usage(c, settings, start=day_start, end=day_start + timedelta(days=1),
                                           cost_only=True)
                if R.is_llm(u)]
    spend = sum((u.cost for u in rows if u.cost is not None), Decimal(0))
    if spend <= budget:
        return None
    key = f"BUDGET_DAILY_LLM:{day_start.date().isoformat()}"
    if _ever_raised(engine, key):
        return None
    return AlertSpec("BUDGET_DAILY_LLM", key, None, None,  # type: ignore[arg-type]  # platform-wide: no facility
                     details={"day": day_start.date().isoformat(), "spend": str(spend), "budget": str(budget)})


def order_cost_specs(engine: Engine, settings: Settings) -> list[AlertSpec]:
    budget = settings.budget_cost_per_order
    if budget is None:
        return []
    with engine.connect() as c:
        by_order = R.by_order(c, settings).groups
        fac = dict(c.execute(text("SELECT shipment_id, destination_facility_id FROM shipments")).all())
    specs = []
    for sid, total in sorted(by_order.items()):
        if sid == "none" or total.cost <= budget:
            continue
        key = f"ORDER_COST_HIGH:{sid}"
        if not _ever_raised(engine, key):
            specs.append(AlertSpec("ORDER_COST_HIGH", key, sid, fac.get(sid),  # type: ignore[arg-type]
                                   details={"cost": str(total.cost), "budget": str(budget)}))
    return specs


def budget_alerts(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """Sweeper job: raise the missing budget alerts (never clears them: they are history, not a live condition)."""
    specs = [s for s in [daily_llm_spec(engine, clock, settings)] if s is not None]
    specs += order_cost_specs(engine, settings)
    if specs:
        reconcile(engine, clock, report, "budget_alerts", ["BUDGET_DAILY_LLM", "ORDER_COST_HIGH"], specs, clears=False)
