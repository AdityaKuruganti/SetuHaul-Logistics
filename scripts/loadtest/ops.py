"""Load-test actor: two ops team members working the console concurrently over real HTTP (httpx).

Endpoints (all under the api base, session cookie + double-submit CSRF exactly as frontend/shared/api.js):
  POST /api/v1/auth/login                      -> body carries csrf_token; cookies setuhaul_session / setuhaul_csrf
  GET  /api/v1/auth/me                         -> refreshes CSRF (used after a 403 CSRF_FAILED)
  GET  /api/v1/ops/facilities                  -> facility ids + time zones
  GET  /api/v1/ops/approval-queue              -> {"requests": [{claim_id, shipment_id, ...}], "book_first": [...]}
  POST /api/v1/ops/bookings/{claim_id}/confirm -> {} ; 200 CONFIRMED, else typed refusal (409/404/422)
  POST /api/v1/ops/bookings/{claim_id}/reject  -> {"reason"} (10 % of the time, kind ops.reject)
  GET  /api/v1/ops/facility/{fid}/gate         -> cards in expected / in_yard / at_dock / leaving (each has next_step)
  POST /api/v1/ops/facility/steps              -> {shipment_id, step, facility_id}; stored as official record
Every POST carries a fresh Idempotency-Key. Both users read the SAME queue / the SAME gate view and pick randomly from
the first few items, so they genuinely race.

Stage sequence (facility/service.py NEXT_STEP, one chain per shipment, no skipping):
  GATE_IN -> SEND_TO_DOCK -> DOCK_IN -> UNLOAD_START -> UNLOAD_END -> GATE_OUT
Rules found in the server code and how this actor respects them:
  * A step other than the next one is refused 409 OUT_OF_ORDER (this is how a lost race on the same truck looks).
  * No written reason is needed when the server clock is used (no event_ts): a late entry or a different dock would
    need late_reason / dock_reason; this actor never sends either, so it always records "now" at the booked dock.
  * There is no "not before window" refusal in the API. The only time rule is for GATE_IN: if the booking's window is on
    another facility-local day than now, the server records an UNEXPECTED_TRUCK (an escalation and a counter), not a
    stage. So this actor only gates a truck in when its window is on today's local day at that facility, and the gate
    view only lists CONFIRMED bookings whose window starts within expected_horizon_min (default 120) of now. A truck
    whose window is further away is simply not offered yet; it is retried each round and picked up when its window
    comes inside the horizon. Skipped trucks are logged once as event "stage_deferred".
  * Steps after GATE_IN follow the facility chain whatever the time (no window check).
Never used: priority, reschedule, hard delete, catch-up, undo, assign-dock.
Outcome tags: won | lost_race | other (+ code = HTTP status and outcome code only, never message text). A 5xx also
emits event "server_error".
"""
from __future__ import annotations

import argparse
import asyncio
import random
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

TIMEOUT = float(__import__("os").environ.get("LOADTEST_OPS_TIMEOUT", "10"))  # seconds; the UI-like default is 10
THINK = (1.0, 3.0)
REJECT_SHARE = 0.10
PICK_FROM_FIRST = 3
STEPS = ("GATE_IN", "SEND_TO_DOCK", "DOCK_IN", "UNLOAD_START", "UNLOAD_END", "GATE_OUT")
COLUMNS = ("leaving", "at_dock", "in_yard", "expected")  # trucks further along first
LOST_RACE_CODES = frozenset({
    "INVALID_STATE", "CLAIM_NOT_FOUND", "WINDOW_TAKEN", "SLOT_NOT_FREE", "ALREADY_BOOKED", "ALREADY_CONFIRMED",
    "OUT_OF_ORDER", "NO_ACTIVE_BOOKING", "REQUEST_PENDING", "NOTHING_TO_UNDO", "IDEMPOTENCY_KEY_REUSED",
})


# ------------------------------------------------------------------------------------------------ pure helpers

def code_of(body) -> str | None:
    """The machine code of an answer: `outcome`, or detail.outcome. Never a message."""
    if not isinstance(body, dict):
        return None
    out = body.get("outcome")
    if out:
        return str(out)
    d = body.get("detail")
    if isinstance(d, dict) and d.get("outcome"):
        return str(d["outcome"])
    return None


def classify(status: int, code: str | None, success_codes=("CONFIRMED", "REJECTED", "RECORDED")) -> str:
    """won | lost_race | other for a command answer."""
    if status == 200 and (code in success_codes):
        return "won"
    if status in (404, 409) or (code in LOST_RACE_CODES):
        return "lost_race"
    return "other"


def next_step(last_step: str | None) -> str | None:
    if last_step is None:
        return STEPS[0]
    i = STEPS.index(last_step)
    return STEPS[i + 1] if i + 1 < len(STEPS) else None


def same_local_day(window_start_iso: str | None, now_iso: str | None, tz: str | None) -> bool:
    """True when the booking window starts on the facility-local day of `now` (the server's GATE_IN rule)."""
    if not window_start_iso or not now_iso:
        return False
    try:
        z = ZoneInfo(tz) if tz else None
        w = datetime.fromisoformat(window_start_iso.replace("Z", "+00:00"))
        n = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
        return w.astimezone(z).date() == n.astimezone(z).date()
    except Exception:  # noqa: BLE001 - a bad value just means "not eligible"
        return False


def actionable_cards(gate: dict, tz: str | None) -> list[dict]:
    """Cards with a next step the actor may take now, further-along trucks first. A GATE_IN is only offered when the
    window is on today's local day (otherwise the server would log an unexpected truck)."""
    out: list[dict] = []
    for col in COLUMNS:
        for c in gate.get(col) or []:
            ns = c.get("next_step")
            if not ns:
                continue
            if ns == "GATE_IN" and (c.get("claim_status") != "CONFIRMED"
                                    or not same_local_day(c.get("window_start"), gate.get("now"), tz)):
                continue
            out.append(c)
    return out


# ------------------------------------------------------------------------------------------------ http session

class Reply:
    def __init__(self, status: int, body, ms: float):
        self.status, self.body, self.ms = status, body, ms

    @property
    def code(self) -> str | None:
        return code_of(self.body)


class OpsSession:
    """One logged-in ops user. All calls are timed, never raise, and re-login / refresh CSRF / back off as needed."""

    def __init__(self, ctx, index: int, username: str, password: str):
        self.ctx, self.name, self._u, self._p = ctx, f"ops{index + 1}", username, password
        self.client = httpx.AsyncClient(base_url=ctx.api_url, timeout=TIMEOUT)
        self.csrf = ""

    async def close(self) -> None:
        await self.client.aclose()

    async def login(self) -> Reply:
        t = time.perf_counter()
        try:
            r = await self.client.post("/api/v1/auth/login", json={"username": self._u, "password": self._p})
            body = _json(r)
            if r.status_code == 200 and isinstance(body, dict):
                self.csrf = body.get("csrf_token") or self.client.cookies.get("setuhaul_csrf") or ""
            return Reply(r.status_code, body, _ms(t))
        except httpx.HTTPError as e:
            return Reply(0, {"outcome": type(e).__name__}, _ms(t))

    async def refresh_csrf(self) -> None:
        try:
            r = await self.client.get("/api/v1/auth/me")
            b = _json(r)
            if r.status_code == 200 and isinstance(b, dict):
                self.csrf = b.get("csrf_token") or self.client.cookies.get("setuhaul_csrf") or self.csrf
        except httpx.HTTPError:
            pass

    async def call(self, method: str, path: str, body: dict | None = None) -> Reply:
        key = str(uuid.uuid4()) if method != "GET" else None
        reply = Reply(0, None, 0.0)
        relogged = csrf_retried = False
        for attempt in range(4):
            headers = {"Accept": "application/json"}
            if method != "GET":
                headers.update({"X-CSRF-Token": self.csrf, "Idempotency-Key": key})
            t = time.perf_counter()
            try:
                r = await self.client.request(method, path, json=body if method != "GET" else None, headers=headers)
                reply = Reply(r.status_code, _json(r), _ms(t))
            except httpx.HTTPError as e:
                return Reply(0, {"outcome": type(e).__name__}, _ms(t))
            if reply.status == 401 and not relogged:
                relogged = True
                if (await self.login()).status == 200:
                    continue
            elif reply.status == 403 and reply.code == "CSRF_FAILED" and not csrf_retried:
                csrf_retried = True
                await self.refresh_csrf()
                continue
            elif reply.status == 429 and attempt < 3:
                await asyncio.sleep(min(8.0, (2 ** attempt) + random.random()))
                continue
            break
        return reply


def _json(r: httpx.Response):
    try:
        return r.json()
    except ValueError:
        return None


def _ms(t0: float) -> float:
    return (time.perf_counter() - t0) * 1000.0


# ------------------------------------------------------------------------------------------------ actor

class OpsActor:
    def __init__(self, ctx, rec, stop: asyncio.Event, index: int, username: str, password: str):
        self.ctx, self.rec, self.stop, self.index = ctx, rec, stop, index
        self.s = OpsSession(ctx, index, username, password)
        self.tz: dict[str, str] = {}
        self.facilities = sorted({o.facility_id for o in ctx.orders if o.facility_id})
        self.deferred: set[str] = set()
        self.finished: set[str] = set()

    def _tags(self, reply: Reply, **extra) -> dict:
        d = {"actor": self.s.name, "code": reply.code, **extra}
        return {k: v for k, v in d.items() if v is not None}

    def _check_5xx(self, reply: Reply, where: str, shipment_id=None) -> None:
        if reply.status >= 500:
            self.rec.event("server_error", where=where, status=reply.status, code=reply.code,
                           shipment_id=shipment_id, actor=self.s.name)

    async def think(self) -> None:
        try:
            await asyncio.wait_for(self.stop.wait(), timeout=random.uniform(*THINK))
        except asyncio.TimeoutError:
            pass

    async def ensure_login(self) -> bool:
        r = await self.s.login()
        self.rec.record("ops.login", r.ms, r.status, actor=self.s.name)
        if r.status != 200:
            return False
        f = await self.s.call("GET", "/api/v1/ops/facilities")
        if f.status == 200 and isinstance(f.body, list):
            self.tz = {x["facility_id"]: x.get("timezone") for x in f.body if isinstance(x, dict)}
            if not self.facilities:
                self.facilities = sorted(self.tz)
        return True

    # -------------------------------------------------------------- approvals
    async def approvals_round(self) -> bool:
        """Returns True when it did a confirm / reject."""
        r = await self.s.call("GET", "/api/v1/ops/approval-queue")
        reqs = (r.body or {}).get("requests", []) if r.status == 200 and isinstance(r.body, dict) else []
        self.rec.record("ops.list_approvals", r.ms, r.status, **self._tags(r, count=len(reqs)))
        self._check_5xx(r, "approval-queue")
        if not reqs:
            return False
        item = random.choice(reqs[:PICK_FROM_FIRST])
        claim, sid = item.get("claim_id"), item.get("shipment_id")
        if not claim:
            return False
        reject = random.random() < REJECT_SHARE
        if reject:
            a = await self.s.call("POST", f"/api/v1/ops/bookings/{claim}/reject",
                                  {"reason": "load test: capacity rejected"})
            kind, ok = "ops.reject", "REJECTED"
        else:
            a = await self.s.call("POST", f"/api/v1/ops/bookings/{claim}/confirm", {})
            kind, ok = "ops.approve", "CONFIRMED"
        outcome = classify(a.status, a.code, (ok,))
        self.rec.record(kind, a.ms, a.status, **self._tags(a, shipment_id=sid, outcome=outcome))
        self._check_5xx(a, kind, sid)
        if outcome == "won":
            self.rec.event("milestone", shipment_id=sid, step="rejected" if reject else "confirmed",
                           actor=self.s.name)
        return True

    # -------------------------------------------------------------- facility stages
    async def stage_round(self) -> bool:
        if not self.facilities:
            return False
        fac = random.choice(self.facilities)
        g = await self.s.call("GET", f"/api/v1/ops/facility/{fac}/gate")
        self.rec.record("ops.gate", g.ms, g.status, **self._tags(g, facility_id=fac))
        self._check_5xx(g, "gate")
        if g.status != 200 or not isinstance(g.body, dict):
            return False
        cards = [c for c in actionable_cards(g.body, self.tz.get(fac)) if c.get("shipment_id") not in self.finished]
        for c in (x for col in ("expected",) for x in g.body.get(col) or []):
            sid = c.get("shipment_id")
            if c.get("next_step") == "GATE_IN" and sid not in self.deferred and c not in cards:
                self.deferred.add(sid)
                self.rec.event("stage_deferred", shipment_id=sid, reason="window_not_today",
                               actor=self.s.name)
        if not cards:
            return False
        c = random.choice(cards[:PICK_FROM_FIRST])
        sid, step = c["shipment_id"], c["next_step"]
        a = await self.s.call("POST", "/api/v1/ops/facility/steps",
                              {"shipment_id": sid, "step": step, "facility_id": c.get("facility_id") or fac})
        outcome = classify(a.status, a.code)
        if a.code == "UNEXPECTED_TRUCK":
            outcome = "other"
        self.rec.record(f"ops.stage.{step}", a.ms, a.status, **self._tags(a, shipment_id=sid, outcome=outcome))
        self._check_5xx(a, f"stage.{step}", sid)
        if outcome == "won":
            self.rec.event("milestone", shipment_id=sid, step=step, actor=self.s.name)
            if step == STEPS[-1]:
                self.finished.add(sid)
        return True

    # -------------------------------------------------------------- loop
    async def run(self) -> None:
        turn = self.index  # the two users start on different actions
        while not self.stop.is_set():
            try:
                if not self.s.csrf and not await self.ensure_login():
                    await self.think()
                    continue
                did = False
                if turn % 2 == 0:
                    did = await self.approvals_round()
                    if not did:
                        did = await self.stage_round()
                else:
                    did = await self.stage_round()
                    if not did:
                        did = await self.approvals_round()
                turn += 1
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - an actor never dies
                self.rec.event("actor_error", actor=self.s.name, error=type(e).__name__)
            await self.think()
        await self.s.close()


async def run(ctx, rec, stop: asyncio.Event) -> None:
    users = list(ctx.ops_users)[:2]
    actors = [OpsActor(ctx, rec, stop, i, u, p) for i, (u, p) in enumerate(users)]
    rec.event("ops_start", users=len(actors))
    await asyncio.gather(*(a.run() for a in actors))
    rec.event("ops_stop")


# ------------------------------------------------------------------------------------------------ smoke

async def _smoke(seconds: int) -> None:
    from scripts.loadtest.common import RESULTS, Ctx, Recorder
    ctx = Ctx.load(RESULTS / "ctx-A.json")
    rec = Recorder(RESULTS / "smoke-ops")
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(seconds, stop.set)
    await run(ctx, rec, stop)
    rec.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--smoke", action="store_true")
    ap.add_argument("--seconds", type=int, default=120)
    args = ap.parse_args()
    if args.smoke:
        asyncio.run(_smoke(args.seconds))
