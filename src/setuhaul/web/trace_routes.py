"""HTML screens for tracing and cost (B14b): trace explorer, request waterfall, chat run view, order trace, cost and
effectiveness (screen 12), per-order cost trace and the price book. Read-only. Role: `settings.trace_cost_roles`
(default OPS_LEAD). The data comes from the B14a read models (`traces.queries`, `traces.fulfilment`, `costs.*`) and the
JSON handlers of `api.trace_cost`; no number is computed from prices here and no message text exists to show (spans and
usage rows are allow-listed at write time)."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import text

from setuhaul.api import trace_cost as api
from setuhaul.api.deps import clock_of, engine_of, settings_of
from setuhaul.api.middleware import note_shipment
from setuhaul.auth import User
from setuhaul.costs import price_book
from setuhaul.errors import InputError
from setuhaul.traces import fulfilment as F
from setuhaul.traces import queries as Q
from setuhaul.web.support import DEFAULT_TZ, page_context, parse_local, render, templates, web_user

router = APIRouter(include_in_schema=False)
ID_RE = re.compile(r"[A-Za-z0-9._:\-]{1,80}")
KINDS = ("http", "chat", "sweeper", "relay", "import")


def lead_user(request: Request, user: User = Depends(web_user)) -> User:
    if user.role not in settings_of(request).trace_cost_roles:
        raise HTTPException(403, "Your role cannot open this screen.")
    return user


def money(value: Any, currency: str | None = None) -> str:
    """Decimal string -> '12.3456' (4 places, never a float); None -> 'unpriced'."""
    if value is None or value == "":
        return "unpriced"
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return ""
    return f"{d:.4f}" + (f" {currency}" if currency else "")


def pct(value: Any) -> str:
    return "n/a" if value is None else f"{float(value) * 100:.1f}%"


def ms(value: Any) -> str:
    if value is None:
        return ""
    v = float(value)
    return f"{v / 1000:.2f} s" if v >= 1000 else f"{v:.1f} ms"


def secs(value: Any) -> str:
    if value is None:
        return "open"
    s = int(round(float(value)))
    return f"{s // 3600}h {s % 3600 // 60}m" if s >= 3600 else (f"{s // 60}m {s % 60}s" if s >= 60 else f"{s}s")


def num(value: Any) -> str:
    return "n/a" if value is None else f"{float(value):.1f}".rstrip("0").rstrip(".")


templates.env.filters.update(money=money, pct=pct, ms=ms, secs=secs, num=num)


def ident(value: str | None) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    if not ID_RE.fullmatch(value):
        raise HTTPException(422, "That id has characters that are not allowed.")
    return value


def _when(value: str | None) -> datetime | None:
    try:
        return parse_local(value, DEFAULT_TZ)
    except InputError:
        raise HTTPException(422, "That date and time is not valid.") from None


def _json(resp) -> dict:
    return json.loads(resp.body)


def ctx(request: Request, user: User, active: str, **extra: Any) -> dict[str, Any]:
    return page_context(request, user, active=active, **extra)


# ------------------------------------------------------------------------------------------------ trace explorer

@router.get("/traces")
def explorer(request: Request, user: User = Depends(lead_user), request_id: str = "", shipment_id: str = "",
             thread_id: str = "", kind: str = "", status: str = "", errors_only: str = "", slow_only: str = "",
             start: str = "", end: str = "", page: int = 0):
    s = settings_of(request)
    kind = kind if kind in KINDS else ""
    status = status if status in ("OK", "ERROR") else ""
    page = max(0, min(page, 1000))
    size = 50
    with engine_of(request).connect() as conn:
        rows = Q.list_requests(conn, s, request_id=ident(request_id), shipment_id=ident(shipment_id),
                               thread_id=ident(thread_id), kind=kind or None, status=status or None,
                               errors_only=bool(errors_only), slow_only=bool(slow_only), start=_when(start),
                               end=_when(end), limit=size + 1, offset=page * size)
        now = clock_of(request).now()
        cases = F.build_cases(conn, s, start=now - timedelta(days=30), end=now + timedelta(seconds=1), now=now)
    stats = F.case_stats(cases, ageing_min=s.case_ageing_min)
    f = {"request_id": request_id, "shipment_id": shipment_id, "thread_id": thread_id, "kind": kind, "status": status,
         "errors_only": errors_only, "slow_only": slow_only, "start": start, "end": end}
    return render(request, "traces.html", ctx(request, user, "traces", rows=rows[:size], more=len(rows) > size,
                                              page=page, f=f, kinds=KINDS, slow_ms=s.slow_request_ms, stats=stats))


@router.get("/traces/panel")
def error_panel(request: Request, user: User = Depends(lead_user)):
    with engine_of(request).connect() as conn:
        panel = Q.error_latency_panel(conn, settings_of(request))
    return render(request, "_trace_panel.html", ctx(request, user, "traces", panel=panel))


@router.get("/traces/requests/{request_id}")
def request_page(request: Request, request_id: str, user: User = Depends(lead_user)):
    request_id = ident(request_id) or ""
    with engine_of(request).connect() as conn:
        detail = Q.request_detail(conn, request_id, settings_of(request))
    if detail is None:
        raise HTTPException(404, "No trace for that request id (it may be older than the retention period).")
    total = float(detail["total_ms"] or 0) or 1.0
    for sp in detail["spans"]:
        sp["left"] = round(min(100.0, max(0.0, sp["offset_ms"] / total * 100)), 2)
        sp["width"] = round(max(0.4, min(100.0 - sp["left"], float(sp["duration_ms"]) / total * 100)), 2)
        sp["attrs"] = sorted((sp.get("attributes") or {}).items())
    return render(request, "trace_request.html", ctx(request, user, "traces", d=detail,
                                                     is_chat=detail["root"]["kind"] == "chat"))


@router.get("/traces/chat/{request_id}")
def chat_page(request: Request, request_id: str, user: User = Depends(lead_user)):
    request_id = ident(request_id) or ""
    with engine_of(request).connect() as conn:
        view = Q.chat_run_view(conn, request_id, settings_of(request))
    if view is None:
        raise HTTPException(404, "No trace for that request id.")
    return render(request, "trace_chat.html", ctx(request, user, "traces", v=view))


@router.get("/traces/orders/{shipment_id}")
def order_page(request: Request, shipment_id: str, user: User = Depends(lead_user)):
    shipment_id = ident(shipment_id) or ""
    note_shipment(request.scope, shipment_id)
    with engine_of(request).connect() as conn:
        view = Q.order_view(conn, shipment_id, settings_of(request))
        cases = F.build_cases(conn, settings_of(request), shipment_id=shipment_id, now=clock_of(request).now(),
                              with_requests=True)
    return render(request, "trace_order.html", ctx(request, user, "traces", v=view, cases=cases))


# ------------------------------------------------------------------------------------------------ cost screens

def _day(value: str, default: datetime, end: bool = False) -> datetime:
    if not value:
        return default
    d = _when(value + "T00:00")
    return d + timedelta(days=1) if end and d else (d or default)


@router.get("/costs")
def cost_screen(request: Request, user: User = Depends(lead_user), facility_id: str = "", customer_account_id: str = "",
                start: str = "", end: str = ""):
    now = clock_of(request).now()
    s_dt = _day(start, now - timedelta(days=30))
    e_dt = _day(end, now + timedelta(seconds=1), end=True)
    if s_dt >= e_dt:
        raise HTTPException(422, "The start must be before the end.")
    fac, cust = ident(facility_id), ident(customer_account_id)
    summary = _json(api.cost_summary(request, s_dt, e_dt, fac, cust))
    comps = summary["cost_by_component"]
    mx = max([float(v["cost"]) for v in comps.values() if v["cost"] is not None] or [0]) or 1.0
    for v in comps.values():
        v["pct"] = round(float(v["cost"] or 0) / mx * 100, 1)
    comps["llm"]["label"], comps["aws"]["label"] = "LLM (Amazon Bedrock)", "AWS infrastructure"
    with engine_of(request).connect() as conn:
        facilities = [dict(r) for r in conn.execute(text(
            "SELECT facility_id, facility_name FROM facilities WHERE active_flag ORDER BY facility_name")).mappings()]
        customers = [dict(r) for r in conn.execute(text(
            "SELECT customer_account_id, customer_name FROM customer_accounts ORDER BY customer_name")).mappings()]
    f = {"facility_id": fac or "", "customer_account_id": cust or "", "start": start, "end": end}
    return render(request, "costs.html", ctx(request, user, "cost", s=summary, f=f, facilities=facilities,
                                             customers=customers))


@router.get("/costs/orders/{shipment_id}")
def order_cost_page(request: Request, shipment_id: str, user: User = Depends(lead_user)):
    shipment_id = ident(shipment_id) or ""
    view = _json(api.order_cost(request, shipment_id))
    return render(request, "cost_order.html", ctx(request, user, "cost", v=view))


@router.get("/costs/prices")
def price_page(request: Request, user: User = Depends(lead_user)):
    with engine_of(request).connect() as conn:
        prices = price_book.list_prices(conn)
    now = clock_of(request).now()
    for p in prices:
        p["current"] = p["effective_from"] <= now and (p["effective_to"] is None or now < p["effective_to"])
    return render(request, "price_book.html", ctx(request, user, "cost", prices=prices))
