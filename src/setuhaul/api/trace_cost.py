"""JSON API for request tracing, fulfilment cases, cost and effectiveness (B14a). The screens (B14b) call these.

Under /api/ops. Role: `settings.trace_cost_roles` (default OPS_LEAD only; OPS may be added by config); STAFF and the
others get 403 and anonymous gets 401. Read-only except `POST /costs/prices` (new price version, CSRF-protected).
Money is returned as strings (Decimal), never floats. No message text or personal data is stored, so none is returned.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field

from setuhaul import db
from setuhaul.api import schemas as m
from setuhaul.api.deps import clock_of, csrf_protect, engine_of, settings_of
from setuhaul.api.localtime import parse_local
from setuhaul.api.middleware import note_shipment
from setuhaul.auth import User
from setuhaul.costs import metrics, price_book
from setuhaul.costs import rollup as R
from setuhaul.errors import InputError
from setuhaul import ops_views
from setuhaul.ledger import write_audit
from setuhaul.traces import fulfilment as F
from setuhaul.traces import queries as Q


def trace_cost_user(request: Request, user: User = Depends(csrf_protect)) -> User:
    if user.role not in settings_of(request).trace_cost_roles:
        raise HTTPException(403, {"outcome": "FORBIDDEN", "reasons": ["ROLE_NOT_ALLOWED"]})
    return user


router = APIRouter(prefix="/ops", tags=["traces-costs"], dependencies=[Depends(trace_cost_user)], responses={
    401: {"model": m.Problem}, 403: {"model": m.Problem, "description": "Role not in trace_cost_roles"},
    422: {"model": m.Problem}})


def out(value: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(jsonable_encoder(value, custom_encoder={Decimal: str}), status_code=status)


def resolve(request: Request, ts: datetime | None, local: str | None) -> datetime | None:
    """`<field>` wins; else `<field>_local` (YYYY-MM-DDTHH:MM) read in settings.default_timezone."""
    if ts is not None:
        return ts
    return parse_local(local, None, settings_of(request).default_timezone)


def window(request: Request, start: datetime | None, end: datetime | None, days: int = 30,
           start_local: str | None = None, end_local: str | None = None) -> tuple[datetime, datetime]:
    start, end = resolve(request, start, start_local), resolve(request, end, end_local)
    now = clock_of(request).now()
    end = end or now + timedelta(seconds=1)
    start = start or end - timedelta(days=days)
    if start >= end:
        raise InputError("start must be before end")
    return start, end


# ------------------------------------------------------------------------------------------------ traces

@router.get("/traces/requests", response_model=m.TraceRequestList)
def requests_list(request: Request, request_id: str | None = None, shipment_id: str | None = None,
                  thread_id: str | None = None, kind: str | None = None, status: str | None = Query(None, pattern="^(OK|ERROR)$"),
                  errors_only: bool = False, slow_only: bool = False, start: AwareDatetime | None = None,
                  end: AwareDatetime | None = None, start_local: str | None = None, end_local: str | None = None,
                  limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    start, end = resolve(request, start, start_local), resolve(request, end, end_local)
    with engine_of(request).connect() as conn:
        rows = Q.list_requests(conn, settings_of(request), request_id=request_id, shipment_id=shipment_id,
                               thread_id=thread_id, kind=kind, status=status, errors_only=errors_only,
                               slow_only=slow_only, start=start, end=end, limit=limit, offset=offset)
    return out({"requests": rows, "slow_ms": settings_of(request).slow_request_ms})


@router.get("/traces/requests/{request_id}", response_model=m.RequestDetail)
def request_detail(request: Request, request_id: str):
    with engine_of(request).connect() as conn:
        detail = Q.request_detail(conn, request_id, settings_of(request))
    if detail is None:
        raise HTTPException(404, {"outcome": "NOT_FOUND"})
    return out(detail)


@router.get("/traces/chat/{request_id}", response_model=m.ChatRun)
def chat_run(request: Request, request_id: str):
    with engine_of(request).connect() as conn:
        view = Q.chat_run_view(conn, request_id, settings_of(request))
    if view is None:
        raise HTTPException(404, {"outcome": "NOT_FOUND"})
    return out(view)


@router.get("/traces/orders/{shipment_id}", response_model=m.OrderTrace)
def order_trace(request: Request, shipment_id: str):
    note_shipment(request.scope, shipment_id)
    with engine_of(request).connect() as conn:
        view = Q.order_view(conn, shipment_id, settings_of(request))
        view["cases"] = F.build_cases(conn, settings_of(request), shipment_id=shipment_id, now=clock_of(request).now(),
                                      with_requests=True)
    return out(view)


@router.get("/traces/panel", response_model=m.ErrorLatencyPanel)
def error_latency(request: Request, start: AwareDatetime | None = None, end: AwareDatetime | None = None,
                  start_local: str | None = None, end_local: str | None = None):
    start, end = resolve(request, start, start_local), resolve(request, end, end_local)
    with engine_of(request).connect() as conn:
        return out(Q.error_latency_panel(conn, settings_of(request), start=start, end=end))


@router.get("/traces/cases", response_model=m.CaseList)
def cases(request: Request, case_type: str | None = Query(None, pattern="^(DRIVER_EXCEPTION|BOOKING_REQUEST|ESCALATION|ORDER|PICKUP)$"),
          shipment_id: str | None = None, start: AwareDatetime | None = None, end: AwareDatetime | None = None,
          with_requests: bool = False, with_stats: bool = True, start_local: str | None = None,
          end_local: str | None = None):
    s = settings_of(request)
    start, end = window(request, start, end, start_local=start_local, end_local=end_local)
    with engine_of(request).connect() as conn:
        found = F.build_cases(conn, s, case_type=case_type, start=start, end=end, shipment_id=shipment_id,
                              now=clock_of(request).now(), with_requests=with_requests)
    return out({"cases": found, "stats": F.case_stats(found, ageing_min=s.case_ageing_min) if with_stats else None})


# ------------------------------------------------------------------------------------------------ costs

@router.get("/costs/summary", response_model=m.CostSummary)
def cost_summary(request: Request, start: AwareDatetime | None = None, end: AwareDatetime | None = None,
                 facility_id: str | None = None, customer_account_id: str | None = None,
                 start_local: str | None = None, end_local: str | None = None):
    """KPI tiles, cost by component, most expensive orders, infra allocation and the data-quality figure."""
    s = settings_of(request)
    start, end = window(request, start, end, start_local=start_local, end_local=end_local)
    with engine_of(request).connect() as conn:
        rows = R.load_priced_usage(conn, s, start=start, end=end, facility_id=facility_id,
                                   customer_account_id=customer_account_id)
        by_comp = R.rollup(rows, R.BY_COMPONENT)
        by_ord = R.rollup(rows, R.BY_ORDER)
        orders = [o for o in {u.shipment_id for u in rows} if o]
        m = metrics.all_metrics(conn, start, end, facility_id, s)
        infra = R.infra_allocation(conn, start, end, s)
        # Infra is allocated over ALL active orders, so it only applies to the unfiltered view.
        if facility_id or customer_account_id:
            infra = {**infra, "bill": None, "per_order": None, "note": "infra is shown for the whole platform only"}
    llm = sum((u.cost for u in rows if R.is_llm(u) and u.cost is not None), Decimal(0))
    total = by_comp.total.cost
    n = len(orders)
    expensive = sorted(((sid, g) for sid, g in by_ord.groups.items() if sid != "none"), key=lambda kv: -kv[1].cost)[:10]
    return out({
        "window": {"start": start, "end": end}, "currencies": by_comp.currencies,
        "kpis": {"cost_per_order": (total / n) if n else None, "metered_cost": total, "orders": n,
                 "llm_share": (llm / total) if total else None, "ops_minutes_per_order": m["ops_minutes"]["per_order"],
                 "automation_rate": m["automation"]["rate"],
                 "escalations_per_100_orders": m["escalations"]["per_100_orders"], "on_time_rate": m["on_time"]["rate"]},
        "cost_by_component": {k: {"cost": g.cost, "unpriced_rows": g.unpriced_rows, "rows": g.rows}
                              for k, g in sorted(by_comp.groups.items(), key=lambda kv: -kv[1].cost)},
        "most_expensive_orders": [{"shipment_id": sid, "cost": g.cost, "unpriced_rows": g.unpriced_rows}
                                  for sid, g in expensive],
        "infra_allocated": infra,
        "data_quality": by_comp.data_quality,
    })


@router.get("/costs/metrics", response_model=m.CostMetrics)
def cost_metrics(request: Request, start: AwareDatetime | None = None, end: AwareDatetime | None = None,
                 facility_id: str | None = None, start_local: str | None = None, end_local: str | None = None):
    start, end = window(request, start, end, start_local=start_local, end_local=end_local)
    with engine_of(request).connect() as conn:
        return out(metrics.all_metrics(conn, start, end, facility_id, settings_of(request)))


@router.get("/costs/orders/{shipment_id}", response_model=m.OrderCost)
def order_cost(request: Request, shipment_id: str):
    """Per-order trace (13d): every usage row in time order with its priced cost, plus the order's requests."""
    note_shipment(request.scope, shipment_id)
    s = settings_of(request)
    with engine_of(request).connect() as conn:
        rows = R.load_priced_usage(conn, s, shipment_id=shipment_id)
        reqs = Q.order_view(conn, shipment_id, s)
    total = R.rollup(rows, R.BY_COMPONENT)
    return out({
        "shipment_id": shipment_id,
        "usage": [{"at": u.occurred_at, "component": u.component, "unit": u.unit, "quantity": u.quantity,
                   "status": u.status, "cost": u.cost, "currency": u.currency, "request_id": u.request_id}
                  for u in rows],
        "by_component": {k: {"cost": g.cost, "unpriced_rows": g.unpriced_rows} for k, g in total.groups.items()},
        "total_cost": total.total.cost, "unpriced_rows": total.total.unpriced_rows,
        "requests": reqs["requests"], "request_total_ms": reqs["total_ms"],
    })


class NewPrice(BaseModel):
    unit: str
    unit_price: Decimal = Field(ge=0)
    per_quantity: Decimal = Field(gt=0)
    currency: str = Field(min_length=3, max_length=8)
    effective_from: AwareDatetime
    provider: str | None = None
    model: str | None = None
    channel: str | None = None


@router.get("/costs/prices", response_model=m.PriceList)
def prices(request: Request, current_only: bool = False):
    """Every price version (or only those in force now), each with `current` = in force now. Money as strings."""
    now = clock_of(request).now()
    with engine_of(request).connect() as conn:
        rows = price_book.list_prices(conn, current_only=current_only, at=now)
    for r in rows:
        r["current"] = r["effective_from"] <= now and (r["effective_to"] is None or now < r["effective_to"])
    return out({"prices": rows})


@router.get("/customers", response_model=m.CustomerList)
def customers(request: Request):
    """Customer accounts, for the cost filter (trace/cost roles only)."""
    with engine_of(request).connect() as conn:
        return out({"customers": ops_views.list_customers(conn)})


@router.post("/costs/prices", response_model=m.PriceAdded, status_code=201)
def add_price(request: Request, body: NewPrice, user: User = Depends(trace_cost_user)):
    """A new price version from `effective_from` (the open version is closed there). Only prices from that instant on
    change: usage before it keeps the old price."""
    try:
        with db.transaction(engine_of(request)) as conn:
            price_id = price_book.add_version(conn, **body.model_dump())
            write_audit(conn, clock_of(request), action="PRICE_VERSION_ADDED", entity_type="price_book",
                        entity_id=str(price_id), shipment_id=None, actor_type="OPS", actor_ref=str(user.user_id),
                        after={"unit": body.unit, "effective_from": body.effective_from.isoformat()})
    except Exception as exc:  # noqa: BLE001 - an overlapping version is the caller's mistake
        if db.sqlstate(exc) == db.EXCLUSION_VIOLATION:
            raise HTTPException(409, {"outcome": "PRICE_OVERLAP"}) from exc
        raise
    return out({"outcome": "OK", "price_id": price_id}, 201)
