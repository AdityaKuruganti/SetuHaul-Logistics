import asyncio
import json
from types import SimpleNamespace

import httpx

from scripts.loadtest import ops


class Rec:
    def __init__(self):
        self.reqs, self.evts = [], []

    def record(self, kind, ms, status, **t):
        self.reqs.append((kind, status, t))

    def event(self, name, **t):
        self.evts.append((name, t))


def test_classify():
    assert ops.classify(200, "CONFIRMED", ("CONFIRMED",)) == "won"
    assert ops.classify(409, "INVALID_STATE", ("CONFIRMED",)) == "lost_race"
    assert ops.classify(404, "CLAIM_NOT_FOUND") == "lost_race"
    assert ops.classify(422, "NOT_FEASIBLE") == "other"
    assert ops.classify(500, "INTERNAL_ERROR") == "other"
    assert ops.classify(200, "RECORDED") == "won"
    assert ops.classify(409, "OUT_OF_ORDER") == "lost_race"


def test_code_of_never_reads_message():
    assert ops.code_of({"outcome": "X", "title": "secret"}) == "X"
    assert ops.code_of({"detail": {"outcome": "Y"}}) == "Y"
    assert ops.code_of([1]) is None


def test_step_sequence():
    seq, s = [], None
    while (s := ops.next_step(s)):
        seq.append(s)
    assert tuple(seq) == ops.STEPS and ops.next_step("GATE_OUT") is None


def test_gate_in_only_same_local_day():
    tz = "Asia/Kolkata"
    gate = {"now": "2026-12-07T10:00:00Z", "expected": [
        {"shipment_id": "A", "next_step": "GATE_IN", "claim_status": "CONFIRMED", "window_start": "2026-12-07T11:00:00Z"},
        {"shipment_id": "B", "next_step": "GATE_IN", "claim_status": "CONFIRMED", "window_start": "2026-12-09T11:00:00Z"},
        {"shipment_id": "C", "next_step": "GATE_IN", "claim_status": "REQUESTED", "window_start": "2026-12-07T11:00:00Z"}],
        "at_dock": [{"shipment_id": "D", "next_step": "UNLOAD_END", "window_start": "2026-12-01T00:00:00Z"}],
        "in_yard": [], "leaving": []}
    ids = [c["shipment_id"] for c in ops.actionable_cards(gate, tz)]
    assert ids == ["D", "A"]


def _actor(handler, orders=()):
    ctx = SimpleNamespace(api_url="http://t", orders=list(orders))
    rec, stop = Rec(), asyncio.Event()
    a = ops.OpsActor(ctx, rec, stop, 0, "u", "p")
    a.s.client = httpx.AsyncClient(base_url="http://t", transport=httpx.MockTransport(handler))
    a.s.csrf = "tok"
    return a, rec


def test_approval_race_lost_and_server_error():
    state = {"n": 0}

    def h(req):
        if req.url.path.endswith("approval-queue"):
            return httpx.Response(200, json={"requests": [{"claim_id": "c1", "shipment_id": "S1"}]})
        state["n"] += 1
        return httpx.Response(409, json={"outcome": "INVALID_STATE", "title": "free text"}) if state["n"] == 1 \
            else httpx.Response(500, json={"outcome": "INTERNAL_ERROR"})

    a, rec = _actor(h)
    ops.REJECT_SHARE = 0.0
    asyncio.run(a.approvals_round())
    asyncio.run(a.approvals_round())
    kinds = [(k, s, t["outcome"]) for k, s, t in rec.reqs if k == "ops.approve"]
    assert kinds == [("ops.approve", 409, "lost_race"), ("ops.approve", 500, "other")]
    assert [e[0] for e in rec.evts] == ["server_error"]
    assert "free text" not in json.dumps(rec.reqs)


def test_stage_won_milestone_and_relogin_on_401():
    calls = []

    def h(req):
        calls.append(req.url.path)
        if req.url.path.endswith("/gate"):
            return httpx.Response(200, json={"now": "2026-12-07T10:00:00Z", "expected": [], "in_yard": [], "leaving": [],
                                             "at_dock": [{"shipment_id": "S9", "facility_id": "F1", "next_step": "GATE_OUT"}]})
        if req.url.path.endswith("auth/login"):
            return httpx.Response(200, json={"csrf_token": "new"})
        if "steps" in req.url.path and req.headers["x-csrf-token"] == "tok":
            return httpx.Response(401, json={"outcome": "UNAUTHENTICATED"})
        return httpx.Response(200, json={"outcome": "RECORDED"})

    a, rec = _actor(h)
    a.facilities = ["F1"]
    assert asyncio.run(a.stage_round())
    assert ("ops.stage.GATE_OUT", 200) == rec.reqs[-1][:2]
    assert ("milestone", ) == tuple(e[0] for e in rec.evts)[:1]
    assert "S9" in a.finished and "/api/v1/auth/login" in calls
