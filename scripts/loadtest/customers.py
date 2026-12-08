"""Customer actors of the load test: one simulated customer per order, tracking it over real HTTP like the portal.

Portal facts (read from src/setuhaul/api/portal.py, portal/lookup.py, portal/ratelimit.py, frontend/track/track.js):
  * There is NO session. The tracking id in the JSON body of `POST {api}/api/v1/portal/track` is the only credential,
    and the page re-posts it on every refresh. So "sign-in" = the first lookup (`portal.signin`), "poll" = repeats.
  * 404 NOT_FOUND is the one answer for every bad id; 429 TOO_MANY_LOOKUPS when the client IP exceeded
    `tracking_lookup_rate_per_min` (default 10 per minute, counted per peer IP, every lookup counts, even probes).
    All simulated customers share ONE IP, so with the default limit nearly every request after the first 10 per
    minute gets 429. The module records each 429 (status 429) and backs off (exponential, jitter, 20..60 s);
    that is the real portal behaviour, not a bug. For a meaningful load run the lead should raise
    TRACKING_LOOKUP_RATE_PER_MIN on the load stack (e.g. 1000), otherwise this actor mostly measures the limiter.
  * "Read ANOTHER order using its own session" has no literal equivalent (no session). The cross probe therefore
    tries to read other orders with the customer's own context: the other order's shipment id and order id, and a
    one-character mutation of its own tracking id, as tracking ids. A refusal (404/429) is a pass; a 200 whose
    order_reference differs from the customer's own is `cross_customer_leak`.

Records: portal.signin, portal.poll, portal.cross_probe (latency, status code or "timeout"/"conn_error", tags
shipment_id and state), `event("portal_seen", shipment_id, state)` on each newly observed state/window,
`event("violation", type=..., ...)` for forbidden fields, cross-customer leaks and a window shown without a
CONFIRMED booking (checked read-only against capacity_claims before AND after the request, so a race is not flagged).
No personal data or response text goes into tags.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from typing import Any, Callable

import httpx

TRACK_PATH = "/api/v1/portal/track"
TIMEOUT_S = 10.0
STAGGER_S = 30.0
POLL_MIN_S, POLL_MAX_S = 10.0, 20.0
BACKOFF_MIN_S, BACKOFF_MAX_S = 20.0, 60.0
SHOWN_STATUSES = ("CONFIRMED", "IN_PROGRESS", "COMPLETED")

ALLOWED_KEYS = {"tracking_id", "order_reference", "headline", "state", "delayed", "window", "expected", "missed_note",
                "window_changes", "milestones", "complete", "cancelled", "on_hold", "facility", "updated_at"}
FORBIDDEN_KEY_PARTS = ("driver", "phone", "truck", "registration", "priority", "chat", "escalat", "message", "handover")


def _walk(obj: Any, path: str = ""):
    """Yield (path, key, value) for every dict entry in a JSON value."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield f"{path}.{k}", str(k), v
            yield from _walk(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk(v, f"{path}[{i}]")


def find_forbidden(body: Any, order: Any, others: list[Any] | None = None) -> list[str]:
    """Reasons (no values) why a journey body is not customer-safe. Empty list = clean.

    Checks: keys outside the allow-list at the top level, key names that spell driver/phone/truck/priority/chat/
    escalation, and the order's own driver id / truck registration / handover code / shipment id (and other orders'
    shipment ids) appearing anywhere in the serialized body.
    """
    if not isinstance(body, dict):
        return ["body_not_object"]
    out: list[str] = []
    extra = sorted(set(body) - ALLOWED_KEYS)
    if extra:
        out.append("unexpected_keys:" + ",".join(extra))
    for _p, key, _v in _walk(body):
        low = key.lower()
        if any(part in low for part in FORBIDDEN_KEY_PARTS):
            out.append(f"forbidden_key:{key}")
    text = json.dumps(body, ensure_ascii=False).lower()
    secrets = {"truck": getattr(order, "truck", None), "driver_id": getattr(order, "driver_id", None),
               "handover_code": getattr(order, "handover_code", None), "shipment_id": getattr(order, "shipment_id", None)}
    for name, val in secrets.items():
        if val and len(str(val)) >= 4 and str(val).lower() in text:
            out.append(f"value_leak:{name}")
    for o in others or []:
        sid = getattr(o, "shipment_id", None)
        if sid and len(str(sid)) >= 4 and str(sid).lower() in text:
            out.append("value_leak:other_shipment_id")
            break
    seen: set[str] = set()
    return [r for r in out if not (r in seen or seen.add(r))]


def classify_probe(status: int | str, body: Any, own_reference: str | None) -> str:
    """'refused' (404/403), 'limited' (429, inconclusive), 'error' (transport/5xx/other), or 'leak' (another order's
    data came back: any 200 whose order_reference is not the customer's own, or a 200 for a deliberately wrong id)."""
    if status in (403, 404):
        return "refused"
    if status == 429:
        return "limited"
    if status == 200:
        ref = body.get("order_reference") if isinstance(body, dict) else None
        # a mutated own tracking id returning own order would also be wrong, but cannot happen unless the id space is
        # tolerant; treat any 200 on a probe as a leak of data the probe id should not unlock.
        return "leak" if ref is not None else "error"
    return "error"


def shown_state(body: dict) -> str:
    win = body.get("window")
    st = str(body.get("state", "?")).lower()
    cur = next((m.get("key") for m in body.get("milestones", []) if m.get("state") in ("CURRENT", "HOLD")), None)
    return f"{st}/{cur or '-'}/{'window' if win else 'window_pending'}"


class DbCheck:
    """Read-only look at capacity_claims; every call runs in a worker thread so the event loop never blocks."""

    def __init__(self, db_url: str):
        from sqlalchemy import create_engine
        url = db_url
        if url.startswith("postgresql://"):
            url = "postgresql+psycopg://" + url[len("postgresql://"):]
        self.engine = create_engine(url, pool_size=2, max_overflow=2, pool_pre_ping=True,
                                    connect_args={"connect_timeout": 3})

    def _confirmed(self, shipment_id: str) -> bool:
        from sqlalchemy import text
        with self.engine.connect() as c:
            c.execute(text("SET TRANSACTION READ ONLY"))
            n = c.execute(text("SELECT count(*) FROM capacity_claims WHERE shipment_id = :s AND status = ANY(:st)"),
                          {"s": shipment_id, "st": list(SHOWN_STATUSES)}).scalar_one()
            return n > 0

    async def has_confirmed(self, shipment_id: str) -> bool | None:
        try:
            return await asyncio.to_thread(self._confirmed, shipment_id)
        except Exception:  # noqa: BLE001  DB trouble must not break the customer actor
            return None

    def close(self) -> None:
        self.engine.dispose()


async def _post(client: httpx.AsyncClient, tracking_id: str) -> tuple[int | str, Any, float]:
    t0 = time.perf_counter()
    try:
        r = await client.post(TRACK_PATH, json={"tracking_id": tracking_id})
    except httpx.TimeoutException:
        return "timeout", None, (time.perf_counter() - t0) * 1000
    except httpx.HTTPError:
        return "conn_error", None, (time.perf_counter() - t0) * 1000
    ms = (time.perf_counter() - t0) * 1000
    try:
        body = r.json()
    except ValueError:
        body = None
    return r.status_code, body, ms


def _mutate(tracking_id: str) -> str:
    """Same shape, different last character (stays in the id alphabet or not: either way it must be 404)."""
    last = tracking_id[-1]
    return tracking_id[:-1] + ("A" if last != "A" else "B")


async def _customer(idx: int, order: Any, orders: list[Any], client: httpx.AsyncClient, rec: Any, stop: asyncio.Event,
                    db: DbCheck | None, rng: random.Random, stagger: float, poll: tuple[float, float]) -> None:
    sid = order.shipment_id

    async def nap(seconds: float) -> None:
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    await nap(rng.uniform(0, stagger))
    signed_in = False
    probed = False
    last_state: str | None = None
    backoff = BACKOFF_MIN_S
    while not stop.is_set():
        kind = "portal.poll" if signed_in else "portal.signin"
        before = await db.has_confirmed(sid) if db else None
        status, body, ms = await _post(client, order.tracking_id)
        after = await db.has_confirmed(sid) if db else None
        tags: dict[str, Any] = {"shipment_id": sid}
        if status == 200 and isinstance(body, dict):
            state = shown_state(body)
            tags["state"] = state
            rec.record(kind, ms, status, **tags)
            signed_in = True
            backoff = BACKOFF_MIN_S
            if body.get("order_reference") is None:
                rec.event("violation", type="portal_bad_body", shipment_id=sid)
            reasons = find_forbidden(body, order, [o for o in orders if o is not order][:50])
            for reason in reasons:
                rec.event("violation", type="forbidden_field", shipment_id=sid, detail=reason)
            if body.get("window") and before is False and after is False:
                rec.event("violation", type="window_without_confirmed", shipment_id=sid)
            if state != last_state:
                last_state = state
                rec.event("portal_seen", shipment_id=sid, state=state)
            if not probed and len(orders) > 1:
                probed = True
                await _probe(order, orders, client, rec, rng)
            await nap(rng.uniform(*poll))
        elif status == 429:
            tags["state"] = "rate_limited"
            rec.record(kind, ms, 429, **tags)
            await nap(backoff * rng.uniform(0.8, 1.2))
            backoff = min(backoff * 1.5, BACKOFF_MAX_S)
        else:
            tags["state"] = "not_found" if status == 404 else "error"
            rec.record(kind, ms, status, **tags)
            if status == 404:
                rec.event("violation", type="own_tracking_id_not_found", shipment_id=sid)
            await nap(rng.uniform(*poll))


async def _probe(order: Any, orders: list[Any], client: httpx.AsyncClient, rec: Any, rng: random.Random) -> None:
    other = rng.choice([o for o in orders if o is not order])
    candidates = [("other_shipment_id", other.shipment_id), ("other_order_id", other.order_id),
                  ("mutated_own_id", _mutate(order.tracking_id))]
    kind_name, probe_id = rng.choice(candidates)
    status, body, ms = await _post(client, probe_id)
    verdict = classify_probe(status, body, None)
    rec.record("portal.cross_probe", ms, status, shipment_id=order.shipment_id, probe=kind_name, verdict=verdict)
    if verdict == "leak":
        rec.event("violation", type="cross_customer_leak", shipment_id=order.shipment_id, probe=kind_name)


async def run(ctx: Any, rec: Any, stop: asyncio.Event, *, limit: int | None = None, stagger: float = STAGGER_S,
              poll: tuple[float, float] = (POLL_MIN_S, POLL_MAX_S)) -> None:
    orders = list(ctx.orders)[: (limit if limit else len(ctx.orders))]
    if not orders:
        rec.event("customers_no_orders")
        return
    db: DbCheck | None
    try:
        db = DbCheck(ctx.db_url)
    except Exception:  # noqa: BLE001
        db = None
        rec.event("customers_db_unavailable")
    rec.event("customers_start", count=len(orders))
    limits = httpx.Limits(max_connections=len(orders) + 5, max_keepalive_connections=len(orders))
    try:
        async with httpx.AsyncClient(base_url=ctx.api_url, timeout=TIMEOUT_S, limits=limits) as client:
            tasks = []
            for i, o in enumerate(orders):
                tasks.append(asyncio.create_task(
                    _customer(i, o, orders, client, rec, stop, db, random.Random(f"{ctx.run_id}:{o.shipment_id}"),
                              stagger, poll)))
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for r in results:
                if isinstance(r, BaseException):
                    rec.event("customer_actor_crashed", error=type(r).__name__)
    finally:
        if db:
            db.close()
        rec.event("customers_stop")


# ------------------------------------------------------------------------------------------------ smoke runner
class _PrintRec:
    def __init__(self) -> None:
        self.rows: list[tuple] = []
        self.events: list[tuple] = []

    def record(self, kind: str, ms: float, status: Any, **tags: Any) -> None:
        self.rows.append((kind, ms, status, tags))

    def event(self, name: str, **tags: Any) -> None:
        self.events.append((name, tags))


async def _smoke(n: int, seconds: float, ctx_path: str) -> int:
    from scripts.loadtest.common import Ctx  # type: ignore
    ctx = Ctx.load(ctx_path)
    rec = _PrintRec()
    stop = asyncio.Event()
    task = asyncio.create_task(run(ctx, rec, stop, limit=n, stagger=min(10.0, seconds / 4), poll=(10.0, 15.0)))
    await asyncio.sleep(seconds)
    stop.set()
    await task
    from collections import Counter
    by: dict[str, Counter] = {}
    lat: dict[str, list[float]] = {}
    for kind, ms, status, _t in rec.rows:
        by.setdefault(kind, Counter())[status] += 1
        lat.setdefault(kind, []).append(ms)
    for kind, c in by.items():
        v = sorted(lat[kind])
        print(f"{kind}: n={len(v)} statuses={dict(c)} p50={v[len(v) // 2]:.0f}ms max={v[-1]:.0f}ms")
    ev = Counter(name for name, _ in rec.events)
    print("events:", dict(ev))
    viol = [t for name, t in rec.events if name == "violation"]
    for t in viol[:10]:
        print("VIOLATION", t)
    return 1 if viol else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--smoke", type=int, default=5, help="number of customers")
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("--ctx", default="docs/loadtest/results/ctx-A.json")
    a = ap.parse_args(argv)
    return asyncio.run(_smoke(a.smoke, a.seconds, a.ctx))


if __name__ == "__main__":
    sys.exit(main())
