"""Bug 2 (load test): a turn holds NO pooled DB connection while the LLM runs; one run per conversation via a lease row."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import TimeoutError as PoolTimeout

from setuhaul import leases
from setuhaul.agent import Deps, build_runner
from setuhaul.llm import ScriptedFakeModel, say
from tests.agent_rig import *  # noqa: F401,F403
from tests.agent_rig import scripted
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.test_driver_ui import phone  # noqa: F401  (fixture)


class SlowModel(ScriptedFakeModel):
    """A fake model that sleeps like an LLM call and records when each call ran."""

    watch = None  # a PoolWatch: records how many connections THIS thread holds while the "LLM" runs
    held_during_call: list = []

    def __init__(self, steps, delay, spans=None):
        super().__init__(steps)
        self.delay, self.spans = delay, spans if spans is not None else []

    def invoke(self, messages, tools):
        if SlowModel.watch is not None:
            SlowModel.held_during_call.append(SlowModel.watch.mine())
        t0 = time.monotonic()
        time.sleep(self.delay)
        out = super().invoke(messages, tools)
        self.spans.append((t0, time.monotonic()))
        return out


class PoolWatch:
    def __init__(self, engine):
        self.engine, self.n, self.peak, self.lock = engine, 0, 0, threading.Lock()
        self.by_thread: dict[int, int] = {}

    def mine(self) -> int:
        return self.by_thread.get(threading.get_ident(), 0)

    def _out(self, *a):
        with self.lock:
            self.n += 1
            self.peak = max(self.peak, self.n)
            t = threading.get_ident()
            self.by_thread[t] = self.by_thread.get(t, 0) + 1

    def _in(self, *a):
        with self.lock:
            self.n -= 1
            t = threading.get_ident()
            self.by_thread[t] = self.by_thread.get(t, 0) - 1

    def __enter__(self):
        event.listen(self.engine, "checkout", self._out)
        event.listen(self.engine, "checkin", self._in)
        return self

    def __exit__(self, *a):
        event.remove(self.engine, "checkout", self._out)
        event.remove(self.engine, "checkin", self._in)


def test_many_concurrent_turns_hold_few_connections(rig):
    n = 30  # the test engine allows 5 connections in total (pool_size=5, max_overflow=0)
    sids = rig.w.shipments(n)
    results = []

    def one(sid):
        return rig.run(SlowModel([say("ok")], 1.0), sid, "hello")

    SlowModel.held_during_call = []
    with PoolWatch(rig.e) as w, ThreadPoolExecutor(n) as ex:
        SlowModel.watch = w
        t0 = time.monotonic()
        results = list(ex.map(one, sids))
        elapsed = time.monotonic() - t0
    SlowModel.watch = None
    print(f"\nPEAK_CHECKED_OUT={w.peak} turns={n} elapsed={elapsed:.1f}s")
    assert all(r.outcome == "REPLIED" and r.reply == "ok" for r in results), [r.outcome for r in results]
    # the load-test bug: every turn kept a connection for the whole LLM call; now none does
    assert len(SlowModel.held_during_call) == n and set(SlowModel.held_during_call) == {0}
    assert w.peak <= 5 and elapsed < 60
    assert rig.one("SELECT count(*) FROM chat_turn_leases WHERE lease_key LIKE 'chat:THR-DRV-W%%'") == 0


def test_two_turns_on_the_same_thread_never_overlap(rig):
    sid = rig.w.shipments(1)[0]
    spans: list = []

    def one(i):
        return rig.run(SlowModel([say("ok")], 0.6, spans), sid, f"hello {i}", mid=f"MSG-LEASE-{rig.w.n}-{i}")

    with ThreadPoolExecutor(2) as ex:
        res = list(ex.map(one, (1, 2)))
    assert all(r.reply == "ok" for r in res)
    (a0, a1), (b0, b1) = sorted(spans)
    assert len(spans) == 2 and b0 >= a1 - 0.01  # the second model call started after the first finished


def test_a_lease_left_by_a_crashed_holder_is_taken_over_after_expiry(rig):
    sid = rig.w.shipments(1)[0]
    thread = f"THR-{rig.driver(sid)}"
    with rig.e.begin() as c:
        c.execute(text("INSERT INTO chat_turn_leases (lease_key, holder, acquired_at, expires_at) VALUES "
                       "(:k, 'crashed', now() - interval '10 minutes', now() + interval '1 second')"), {"k": f"chat:{thread}"})
    s = rig.s.model_copy(update={"chat_turn_wait_seconds": 0.2})
    with pytest.raises(leases.LeaseBusy):  # still live: not taken, and it is not a 500-style crash
        rig.run(scripted(say("no")), sid, "hello", settings=s)
    time.sleep(1.1)
    res = rig.run(scripted(say("yes")), sid, "hello again", settings=s)
    assert res.reply == "yes"
    assert rig.one("SELECT count(*) FROM chat_turn_leases WHERE lease_key = :k", k=f"chat:{thread}") == 0


def test_a_long_turn_renews_its_lease(rig):
    k = "chat:THR-RENEW"
    with leases.lease(rig.e, k, ttl_s=0.6, wait_s=1, poll_ms=10):
        time.sleep(1.5)  # outlives the TTL: the heartbeat keeps it
        assert not leases.try_acquire(rig.e, k, "other", 0.6)
    assert leases.try_acquire(rig.e, k, "other", 0.6)
    leases.release(rig.e, k, "other")


@pytest.mark.parametrize("path", ["/api/driver/messages", "/api/v1/driver/messages"])
def test_pool_exhaustion_is_a_503_with_retry_after_not_a_500(rig, phone, path):
    p = phone(model=scripted(say("x")))
    p.login()

    def exhausted(**kw):
        raise PoolTimeout("QueuePool limit of size 5 overflow 0 reached, connection timed out")

    p.app.state.chat_run = exhausted
    r = p.c.post(path, json={"client_message_id": "c-pool-1", "text": "hi"}, headers={"X-CSRF-Token": p.csrf})
    assert r.status_code == 503 and r.headers["retry-after"].isdigit()
    assert r.json()["outcome"] == "SERVICE_OVERLOADED"
