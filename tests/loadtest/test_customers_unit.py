"""Unit tests for scripts/loadtest/customers.py (no network, no database)."""
import asyncio
import importlib.util
import pathlib
from dataclasses import dataclass

_p = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "loadtest" / "customers.py"
_spec = importlib.util.spec_from_file_location("customers_under_test", _p)
c = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(c)


@dataclass
class O:
    order_id: str = "ORD-1"
    shipment_id: str = "SHP-0001"
    tracking_id: str = "TRK-AAAA-BBBB"
    handover_code: str = "HC123456"
    truck: str = "MH12AB1234"
    facility_id: str = "F1"
    driver_id: str = "DRV-0007"


CLEAN = {"tracking_id": "TRK-AAAA-BBBB", "order_reference": "PO-9", "headline": "On the way", "state": "ON_TRACK",
         "delayed": False, "window": {"label": "Mon", "facility": "X"}, "expected": "", "missed_note": "",
         "window_changes": [], "milestones": [{"key": "created", "title": "Order created", "state": "DONE", "time": "", "detail": ""}],
         "complete": False, "cancelled": False, "on_hold": False, "facility": "X", "updated_at": "10:00"}


def test_clean_body_passes():
    assert c.find_forbidden(CLEAN, O()) == []


def test_extra_and_forbidden_keys():
    b = dict(CLEAN, driver_name="Ravi", priority="HIGH")
    r = c.find_forbidden(b, O())
    assert any(x.startswith("unexpected_keys") for x in r)
    assert "forbidden_key:driver_name" in r and "forbidden_key:priority" in r


def test_nested_forbidden_key_and_value_leak():
    b = dict(CLEAN, milestones=[{"key": "x", "title": "Driver MH12AB1234 phone", "state": "DONE", "time": "", "detail": "",
                                 "escalations": []}])
    r = c.find_forbidden(b, O())
    assert "forbidden_key:escalations" in r and "value_leak:truck" in r


def test_other_shipment_id_leak():
    b = dict(CLEAN, headline="see SHP-0002")
    assert "value_leak:other_shipment_id" in c.find_forbidden(b, O(), [O(shipment_id="SHP-0002")])


def test_probe_classification():
    assert c.classify_probe(404, {"detail": "NOT_FOUND"}, "PO-9") == "refused"
    assert c.classify_probe(403, None, "PO-9") == "refused"
    assert c.classify_probe(429, None, "PO-9") == "limited"
    assert c.classify_probe(200, CLEAN, "PO-9") == "leak"
    assert c.classify_probe("timeout", None, "PO-9") == "error"
    assert c.classify_probe(500, None, "PO-9") == "error"


def test_shown_state_and_mutate():
    assert c.shown_state(CLEAN).startswith("on_track/")
    assert c._mutate("TRK-AAAA-BBBB") != "TRK-AAAA-BBBB"
    assert c._mutate("TRK-AAAA-BBBA") != "TRK-AAAA-BBBA"


class Rec:
    def __init__(self):
        self.rows, self.events = [], []

    def record(self, kind, ms, status, **t):
        self.rows.append((kind, status, t))

    def event(self, name, **t):
        self.events.append((name, t))


def test_actor_with_fake_transport(monkeypatch):
    """Customer signs in, is polled, probes another order (404), reports portal_seen, and survives a timeout."""
    calls = []

    async def fake_post(client, tid):
        calls.append(tid)
        if tid == "TRK-AAAA-BBBB":
            return (200, CLEAN, 5.0) if calls.count(tid) != 3 else ("timeout", None, 10000.0)
        return 404, {"detail": "NOT_FOUND"}, 3.0

    monkeypatch.setattr(c, "_post", fake_post)

    class NoDb:
        def __init__(self, url): pass
        async def has_confirmed(self, s): return None
        def close(self): pass
    monkeypatch.setattr(c, "DbCheck", NoDb)

    class Ctx:
        orders = [O(), O(order_id="ORD-2", shipment_id="SHP-0002", tracking_id="TRK-CCCC-DDDD")]
        api_url = "http://x"
        db_url = "postgresql://invalid:invalid@127.0.0.1:1/none_test"
        run_id = "t"

    async def go():
        rec, stop = Rec(), asyncio.Event()
        t = asyncio.create_task(c.run(Ctx(), rec, stop, limit=2, stagger=0.0, poll=(0.05, 0.1)))
        await asyncio.sleep(0.6)
        stop.set()
        await t
        return rec

    rec = asyncio.run(go())
    kinds = {k for k, _, _ in rec.rows}
    assert {"portal.signin", "portal.poll", "portal.cross_probe"} <= kinds
    assert any(n == "portal_seen" for n, _ in rec.events)
    assert not any(n == "violation" and t.get("type") == "cross_customer_leak" for n, t in rec.events)
    assert any(s == "timeout" for _, s, _ in rec.rows)
