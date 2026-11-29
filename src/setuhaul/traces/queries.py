"""Trace explorer queries (read-only) and the retention job.

* `list_requests`   : root spans with LLM tokens and cost per request (filters: request id, shipment, thread, kind,
                      status, errors only, slow only, time range).
* `request_detail`  : the span tree (waterfall: offsets + widths in ms, duration and self time, category), per-span
                      usage and cost, the time split by category, and the traceparent.
* `order_view`      : every request of one shipment in time order, cost per request and in total.
* `chat_run_view`   : graph path (node sequence), tool calls with outcomes, guard blocks, LLM calls with tokens.
* `error_latency_panel` : p50 / p95 latency per route / operation, error rate per route, slowest, recent errors.
* `prune_spans`     : delete spans older than `trace_retention_days`; `prune_usage` deletes usage older than
                      `usage_retention_months` (the only allowed DELETE: the transaction sets `setuhaul.retention`).
Span attributes were allow-listed at export time, so nothing here can leak text or personal data.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Connection, text

from setuhaul.config import Settings, get_settings
from setuhaul.costs import rollup as R

_ROOT_COLS = """s.request_id, s.trace_id, s.span_id, s.kind, s.operation, s.component, s.name, s.trace_key,
    s.thread_id, s.started_at, s.duration_ms, s.status, s.error_type, s.attributes"""


def _row(r) -> dict[str, Any]:
    d = dict(r)
    for k in ("duration_ms", "self_ms"):
        if k in d and d[k] is not None:
            d[k] = float(d[k])
    return d


def _request_costs(conn: Connection, settings: Settings, request_ids: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not request_ids:
        return out
    rows = R.load_priced_usage(conn, settings, request_ids=request_ids)
    for rid, grp in R.rollup(rows, R.BY_REQUEST).groups.items():
        llm = sum((u.quantity for u in rows if u.request_id == rid and R.is_llm(u)), Decimal(0))
        out[rid] = {"cost": grp.cost, "unpriced_rows": grp.unpriced_rows, "llm_tokens": llm}
    return out


def list_requests(conn: Connection, settings: Settings | None = None, *, request_id: str | None = None,
                  shipment_id: str | None = None, thread_id: str | None = None, kind: str | None = None,
                  status: str | None = None, errors_only: bool = False, slow_only: bool = False,
                  start: datetime | None = None, end: datetime | None = None, limit: int = 100,
                  offset: int = 0) -> list[dict]:
    settings = settings or get_settings()
    rows = conn.execute(text(f"""
        SELECT {_ROOT_COLS} FROM trace_spans s
        WHERE s.is_root
          AND (CAST(:rid AS text) IS NULL OR s.request_id = :rid)
          AND (CAST(:sid AS text) IS NULL OR s.trace_key = :sid)
          AND (CAST(:tid AS text) IS NULL OR s.thread_id = :tid)
          AND (CAST(:kind AS text) IS NULL OR s.kind = :kind)
          AND (CAST(:status AS text) IS NULL OR s.status = :status)
          AND (NOT :errors OR s.status = 'ERROR')
          AND (NOT :slow OR s.duration_ms > :slow_ms)
          AND (CAST(:start AS timestamptz) IS NULL OR s.started_at >= :start)
          AND (CAST(:end AS timestamptz) IS NULL OR s.started_at < :end)
        ORDER BY s.started_at DESC, s.id DESC LIMIT :limit OFFSET :offset"""),
        {"rid": request_id, "sid": shipment_id, "tid": thread_id, "kind": kind, "status": status,
         "errors": errors_only, "slow": slow_only, "slow_ms": settings.slow_request_ms, "start": start, "end": end,
         "limit": max(1, min(limit, 500)), "offset": max(0, offset)}).mappings().all()
    ids = [r["request_id"] for r in rows if r["request_id"]]
    costs = _request_costs(conn, settings, ids)
    out = []
    for r in rows:
        d = _row(r)
        attrs = d.pop("attributes") or {}
        c = costs.get(d["request_id"], {})
        d.update({"route": attrs.get("http.route") or d["operation"], "http_status": attrs.get("http.status_code"),
                  "actor_role": attrs.get("actor_role"), "outcome": attrs.get("outcome"),
                  "traceparent": attrs.get("traceparent"), "llm_tokens": float(c.get("llm_tokens", 0)),
                  "cost": c.get("cost", Decimal(0)), "unpriced_rows": c.get("unpriced_rows", 0)})
        out.append(d)
    return out


def request_detail(conn: Connection, request_id: str, settings: Settings | None = None) -> dict | None:
    settings = settings or get_settings()
    spans = [_row(r) for r in conn.execute(text(
        "SELECT * FROM trace_spans WHERE request_id = :r ORDER BY started_at, id"), {"r": request_id}).mappings()]
    if not spans:
        return None
    usage = R.load_priced_usage(conn, settings, request_id=request_id)
    by_span: dict[str, list] = {}
    for u in usage:
        by_span.setdefault(u.span_id or "", []).append(u)
    root = next((s for s in spans if s["is_root"]), spans[0])
    t0 = root["started_at"]
    children: dict[str | None, list[dict]] = {}
    for s in spans:
        children.setdefault(s["parent_span_id"], []).append(s)
    ordered: list[dict] = []

    def walk(span: dict, depth: int) -> None:
        mine = by_span.get(span["span_id"], [])
        span = {**span, "depth": depth, "offset_ms": round((span["started_at"] - t0).total_seconds() * 1000, 3),
                "usage_rows": len(mine),
                "llm_tokens": float(sum((u.quantity for u in mine if R.is_llm(u)), Decimal(0))),
                "cost": sum((u.cost for u in mine if u.cost is not None), Decimal(0)),
                "unpriced_rows": sum(1 for u in mine if u.status == R.UNPRICED)}
        ordered.append(span)
        for c in children.get(span["span_id"], []):
            walk(c, depth + 1)

    walk(root, 0)
    seen = {s["span_id"] for s in ordered}
    for s in spans:  # spans whose parent is not stored (e.g. detached): listed flat after the tree
        if s["span_id"] not in seen:
            walk(s, 1)
    split = {c: 0.0 for c in ("app", "db", "llm", "tool", "wait")}
    for s in spans:
        split[s["category"]] += s["self_ms"]
    total = R.rollup(usage)
    return {"request_id": request_id, "root": {k: root[k] for k in ("trace_id", "span_id", "kind", "operation", "status",
                                                                    "duration_ms", "trace_key", "thread_id", "started_at")},
            "traceparent": (root["attributes"] or {}).get("traceparent"), "spans": ordered,
            "time_split_ms": {k: round(v, 3) for k, v in split.items()}, "total_ms": root["duration_ms"],
            "cost": total.total.cost, "unpriced_rows": total.total.unpriced_rows}


def order_view(conn: Connection, shipment_id: str, settings: Settings | None = None) -> dict:
    settings = settings or get_settings()
    reqs = list_requests(conn, settings, shipment_id=shipment_id, limit=500)
    reqs.sort(key=lambda r: r["started_at"])
    total = sum((r["cost"] for r in reqs), Decimal(0))
    return {"shipment_id": shipment_id, "requests": reqs, "total_cost": total,
            "total_ms": round(sum(r["duration_ms"] for r in reqs), 3)}


def chat_run_view(conn: Connection, request_id: str, settings: Settings | None = None) -> dict | None:
    """The chatbot run behind one request: node path, tool calls, guard blocks, LLM calls. Components follow the
    B9 naming (`graph`, `node`, `agent_tool`, `llm`, `tool_guard` / `output_guard`); anything else is ignored."""
    settings = settings or get_settings()
    detail = request_detail(conn, request_id, settings)
    if detail is None:
        return None
    spans = detail["spans"]
    guards = set(settings.guard_components)

    def a(s: dict) -> dict:
        return s["attributes"] or {}

    return {
        "request_id": request_id,
        "graph_path": [a(s).get("node") or s["operation"] for s in spans if s["component"] == "node"],
        "tool_calls": [{"tool": a(s).get("tool") or s["operation"], "outcome": a(s).get("outcome"),
                        "duration_ms": s["duration_ms"]} for s in spans if s["component"] == "agent_tool"],
        "guard_blocks": [{"guard": s["component"], "reason": a(s).get("reason_code") or a(s).get("guard_outcome"),
                          "outcome": a(s).get("outcome")} for s in spans
                         if s["component"] in guards and (a(s).get("outcome") == "BLOCKED"
                                                          or a(s).get("guard_outcome") == "BLOCKED")],
        "llm_calls": [{"provider": a(s).get("provider"), "model": a(s).get("model"),
                       "input_tokens": a(s).get("input_tokens"), "output_tokens": a(s).get("output_tokens"),
                       "duration_ms": s["duration_ms"], "retries": a(s).get("retry"),
                       "guardrail_intervened": a(s).get("guardrail_intervened")} for s in spans
                      if s["component"] == "llm"],
        "total_ms": detail["total_ms"], "cost": detail["cost"],
    }


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    pos = (len(v) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (pos - lo), 3)


def error_latency_panel(conn: Connection, settings: Settings | None = None, *, start: datetime | None = None,
                        end: datetime | None = None) -> dict:
    settings = settings or get_settings()
    rows = conn.execute(text("""
        SELECT kind, CASE WHEN kind = 'http' THEN coalesce(attributes->>'http.route', 'unmatched') ELSE operation END AS route,
               request_id, duration_ms, status, error_type, started_at
        FROM trace_spans WHERE is_root
          AND (CAST(:s AS timestamptz) IS NULL OR started_at >= :s) AND (CAST(:e AS timestamptz) IS NULL OR started_at < :e)
        ORDER BY started_at"""), {"s": start, "e": end}).mappings().all()
    per: dict[str, list] = {}
    for r in rows:
        per.setdefault(f"{r['kind']}:{r['route']}", []).append(r)
    routes = []
    for key, rs in sorted(per.items()):
        durs = [float(r["duration_ms"]) for r in rs]
        errs = sum(1 for r in rs if r["status"] == "ERROR")
        routes.append({"route": key, "requests": len(rs), "p50_ms": _pct(durs, 0.5), "p95_ms": _pct(durs, 0.95),
                       "error_rate": round(errs / len(rs), 4)})
    slowest = sorted(rows, key=lambda r: -r["duration_ms"])[:10]
    recent = [r for r in reversed(rows) if r["status"] == "ERROR"][:settings.trace_recent_errors_limit]
    pick = lambda r: {"request_id": r["request_id"], "route": f"{r['kind']}:{r['route']}",  # noqa: E731
                      "duration_ms": float(r["duration_ms"]), "status": r["status"], "error_type": r["error_type"],
                      "started_at": r["started_at"]}
    return {"routes": routes, "slowest": [pick(r) for r in slowest], "recent_errors": [pick(r) for r in recent]}


# ------------------------------------------------------------------------------------------------ retention

def prune_spans(conn: Connection, now: datetime, settings: Settings | None = None) -> int:
    """Delete spans older than `trace_retention_days`. Younger spans are never touched."""
    settings = settings or get_settings()
    cutoff = now - timedelta(days=settings.trace_retention_days)
    return conn.execute(text("DELETE FROM trace_spans WHERE started_at < :c"), {"c": cutoff}).rowcount


def prune_usage(conn: Connection, now: datetime, settings: Settings | None = None) -> int:
    """Delete usage events older than `usage_retention_months` (30-day months). Only possible inside this call:
    the append-only trigger allows DELETE only when `setuhaul.retention` is on for the transaction."""
    settings = settings or get_settings()
    cutoff = now - timedelta(days=30 * settings.usage_retention_months)
    conn.execute(text("SELECT set_config('setuhaul.retention', 'on', true)"))
    return conn.execute(text("DELETE FROM usage_events WHERE occurred_at < :c"), {"c": cutoff}).rowcount
