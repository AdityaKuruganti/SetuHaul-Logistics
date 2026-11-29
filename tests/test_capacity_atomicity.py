"""B4: one transaction per operation (audit + outbox roll back with it), tracing, no personal data in events."""
from __future__ import annotations

import json

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from setuhaul import capacity as cap
from setuhaul.capacity import results as R, service
from setuhaul.tracing import configure_tracing
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, OPS_ACTOR, key
from tests.test_capacity_bookings import Ctx


@pytest.fixture
def ctx(world, cap_engine, clock, settings):
    return Ctx(world, cap_engine, clock, settings)


def rows(w, sid):
    return (w.count("capacity_claims", "shipment_id = :s", s=sid), w.count("appointments", "shipment_id = :s", s=sid),
            w.count("audit_log", "shipment_id = :s", s=sid), w.count("outbox", "shipment_id = :s", s=sid),
            w.count("idempotency_keys", "key LIKE 'atom-%'"))


def test_failure_after_audit_rolls_back_the_whole_swap(ctx, monkeypatch):
    """The outbox write fails at the very end of confirm_booking (after the old booking was cancelled, the
    claim moved and the audit rows written): everything must roll back, including the key."""
    w = ctx.w
    (sid,) = w.shipments()
    old = ctx.booked(sid, 9)
    new = ctx.requested(sid, 11)
    before = rows(w, sid)
    real = service.write_outbox

    def boom(conn, clock, **kw):
        if kw["event_type"] == "BOOKING_CONFIRMED":
            raise RuntimeError("outbox down")
        return real(conn, clock, **kw)

    monkeypatch.setattr(service, "write_outbox", boom)
    with pytest.raises(RuntimeError):
        cap.confirm_booking(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key="atom-1", claim_id=new,
                            target_start_slot_id=w.slot(2, 11))
    monkeypatch.undo()
    assert rows(w, sid) == before
    assert w.claim(old)["status"] == "CONFIRMED" and w.claim(new)["status"] == "REQUESTED"
    assert w.claim(new)["slot_id"] == w.slot(0, 11)  # the move was undone too
    # and the same key can simply be retried once the outbox is back
    assert cap.confirm_booking(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key="atom-1", claim_id=new).outcome == R.CONFIRMED


def test_failure_in_hold_leaves_nothing_behind(ctx, monkeypatch):
    w = ctx.w
    (sid,) = w.shipments()
    before = rows(w, sid)
    monkeypatch.setattr(service, "write_audit", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("audit down")))
    with pytest.raises(RuntimeError):
        cap.hold_window(ctx.e, ctx.c, ctx.s, actor=DRIVER_OF(sid), idempotency_key="atom-2", shipment_id=sid,
                        **w.window_kwargs(9))
    monkeypatch.undo()
    assert rows(w, sid) == before


def test_spans_carry_the_shipment_id(ctx):
    exporter = InMemorySpanExporter()
    configure_tracing(exporter)
    try:
        w = ctx.w
        (sid,) = w.shipments()
        h = ctx.hold(sid)
        ctx.request(h.claim_id, sid)
        cap.search_windows(ctx.e, ctx.c, sid, after=ctx.c.now(), settings=ctx.s)
        spans = {s.name: s for s in exporter.get_finished_spans()}
        for name in ("capacity.hold_window", "capacity.request_booking", "capacity.search_windows"):
            assert spans[name].attributes["shipment_id"] == sid, name
        assert spans["capacity.hold_window"].attributes["outcome"] == R.HELD
    finally:
        configure_tracing(None)


def test_outbox_and_audit_payloads_hold_ids_and_codes_only(ctx):
    w = ctx.w
    (sid,) = w.shipments()
    ctx.confirmed(sid, 9)
    drv = w.one("SELECT driver_name, phone FROM drivers WHERE driver_id = (SELECT driver_id FROM shipments WHERE shipment_id = :s)", s=sid)
    blob = json.dumps([dict(r) for r in w.q("SELECT payload FROM outbox WHERE shipment_id = :s", s=sid)], default=str)
    blob += json.dumps([dict(r) for r in w.q("SELECT before, after FROM audit_log WHERE shipment_id = :s", s=sid)], default=str)
    assert drv["driver_name"] not in blob and drv["phone"] not in blob
