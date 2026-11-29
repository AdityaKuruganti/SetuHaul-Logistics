"""B11 notifications (minimal): routing, internal events never enqueued, exactly-once relay, retry -> DEAD -> E7,
crash safety, consignee payload limits, metering. Runs on the sweeper scratch database (its own worlds)."""
from __future__ import annotations

import json
import threading
from datetime import timedelta

import pytest
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.ledger import INTERNAL_EVENTS, write_outbox
from setuhaul.notify import routing, tracking
from setuhaul.notify.channels import DriverChatChannel, FailingChannel, FakeEmailChannel
from setuhaul.notify.relay import relay_once, run_relay_forever
from tests.sweeper_fixtures import *  # noqa: F401,F403
from tests.sweeper_fixtures import DRIVER_OF, NOW, OPS_ACTOR, key

EXPECTED_ROUTED = {
    "BOOKING_CONFIRMED", "BOOKING_MOVED", "BOOKING_REQUESTED", "WAITLIST_OFFER", "WAITLIST_OFFER_LOST",
    "CANCEL_PROMPT_EXPIRED", "NO_SHOW", "DRIVER_SEND_TO_DOCK", "DRIVER_UNLOAD_DONE", "DRIVER_REPLY", "ORDER_CANCELLED"}


@pytest.fixture(autouse=True)
def _no_tracking_provider():
    tracking.set_provider(None)
    yield
    tracking.set_provider(None)


def enqueue(ctx, event, sid, payload=None, *, aggregate="capacity_claim", agg_id=None, dedupe=None):
    with ctx.e.begin() as c:
        return write_outbox(c, ctx.c, event_type=event, aggregate_type=aggregate, aggregate_id=agg_id or key("agg"),
                            shipment_id=sid, payload=payload or {}, dedupe_key=dedupe or key("dk"))


def add_customer(ctx, sid):
    """A customer account + one active user for the world's shipments (customer_name 'Customer X')."""
    with ctx.e.begin() as c:
        c.execute(text("INSERT INTO customer_accounts (customer_account_id, customer_name, created_at) "
                       "VALUES ('CA-X-B11', 'Customer X', :n) ON CONFLICT DO NOTHING"), {"n": NOW})
        if not c.execute(text("SELECT 1 FROM customer_users WHERE lower(email) = 'b11@example.test'")).first():
            c.execute(text("INSERT INTO customer_users (customer_account_id, email, display_name, created_at) "
                           "VALUES ('CA-X-B11', 'b11@example.test', 'B11 user', :n)"), {"n": NOW})


def outbox_rows(ctx, sid):
    return ctx.w.q("SELECT * FROM outbox WHERE shipment_id = :s ORDER BY id", s=sid)


def notes(ctx, sid):
    return ctx.w.q("SELECT n.* FROM notifications n JOIN outbox o ON o.id = n.outbox_id WHERE o.shipment_id = :s "
                   "ORDER BY n.id", s=sid)


def chat_texts(ctx, sid):
    return [r["message_text"] for r in ctx.w.q(
        "SELECT m.message_text FROM chat_messages m JOIN chat_threads t ON t.thread_id = m.thread_id "
        "WHERE t.shipment_id = :s AND m.sender_type = 'SYSTEM' ORDER BY m.message_ts, m.chat_message_id", s=sid)]


def relay(ctx, **kw):
    return relay_once(ctx.e, ctx.c, ctx.s, **kw)


# ------------------------------------------------------------------------------------------------ routing

def test_routing_table_covers_exactly_the_sent_event_types():
    assert set(routing.ROUTED_EVENTS) == EXPECTED_ROUTED
    assert not (routing.ROUTED_EVENTS & INTERNAL_EVENTS)


def test_internal_events_create_no_outbox_row(ctx):
    (sid,) = ctx.w.shipments(1)
    for ev in ("BOOKING_RELEASED_FOR_MOVE", "HOLD_CREATED", "SLOT_FREED", "OPS_ALERT_RAISED", "ORDER_CHECKED",
               "ESCALATION_RAISED", "SOMETHING_NEW"):
        assert enqueue(ctx, ev, sid) is None
    assert outbox_rows(ctx, sid) == []
    h = ctx.hold(sid, 9)  # a real hold: HOLD_CREATED stays in the audit log only
    assert h.outcome == R.HELD
    assert ctx.w.count("outbox", "shipment_id = :s", s=sid) == 0


def test_confirmed_goes_to_driver_chat_and_consignee_only_after_ops_confirms(ctx):
    (sid,) = ctx.w.shipments(1)
    add_customer(ctx, sid)
    claim = ctx.requested(sid, 9)
    relay(ctx)  # BOOKING_REQUESTED -> the driver, worded as NOT confirmed
    assert any("NOT confirmed" in t for t in chat_texts(ctx, sid))
    assert not any(n["channel"] == "consignee_email" for n in notes(ctx, sid))
    r = cap.confirm_booking(ctx.e, ctx.c, ctx.s, actor=OPS_ACTOR, idempotency_key=key("cf"), claim_id=claim)
    assert r.outcome == R.CONFIRMED
    rep = relay(ctx)
    assert rep.errors == [] and len(notes(ctx, sid)) == 3
    texts = chat_texts(ctx, sid)
    assert any("confirmed your unloading slot" in t for t in texts)
    assert {n["channel"] for n in notes(ctx, sid)} == {"driver_chat", "consignee_email"}
    assert all(n["status"] == "SENT" for n in notes(ctx, sid))
    assert {r["status"] for r in outbox_rows(ctx, sid)} == {"DELIVERED"}


def test_stale_confirmed_event_plans_nothing(ctx):
    """The message is built from the booking's state now: a BOOKING_CONFIRMED event whose booking is not confirmed
    (here a request still waiting for ops) says nothing, so nothing is ever told as confirmed before ops confirms."""
    (sid,) = ctx.w.shipments(1)
    add_customer(ctx, sid)
    claim = ctx.requested(sid, 9)
    enqueue(ctx, "BOOKING_CONFIRMED", sid, {"claim_id": claim})
    mail = FakeEmailChannel()
    rep = relay(ctx, channels={"driver_chat": DriverChatChannel(), "consignee_email": mail})
    assert mail.sent == [] and not any("confirmed your" in t for t in chat_texts(ctx, sid))
    assert rep.nothing_to_send >= 1


def test_static_driver_events_and_driver_reply(ctx):
    (sid,) = ctx.w.shipments(1)
    enqueue(ctx, "NO_SHOW", sid)
    enqueue(ctx, "CANCEL_PROMPT_EXPIRED", sid)
    enqueue(ctx, "DRIVER_SEND_TO_DOCK", sid, {"dock_code": "D1"})
    enqueue(ctx, "DRIVER_UNLOAD_DONE", sid)
    enqueue(ctx, "WAITLIST_OFFER_LOST", sid)
    relay(ctx)
    drv = [n for n in notes(ctx, sid) if n["channel"] == "driver_chat"]
    assert len(drv) == 5 and all(n["status"] == "SENT" for n in drv)
    texts = " | ".join(chat_texts(ctx, sid))
    assert "proceed to dock D1" in texts and "released" in texts
    # DRIVER_REPLY: the agent's reply is already in the thread; the relay confirms it and writes nothing new
    thread = ctx.w.one("SELECT thread_id FROM chat_threads WHERE shipment_id = :s", s=sid)["thread_id"]
    with ctx.e.begin() as c:
        c.execute(text("INSERT INTO chat_messages (chat_message_id, thread_id, sender_type, message_text, message_ts) "
                       "VALUES ('MSG-A-b11x', :t, 'AGENT', 'hello', :n)"), {"t": thread, "n": NOW})
    before = len(chat_texts(ctx, sid))
    enqueue(ctx, "DRIVER_REPLY", sid, {"chat_message_id": "MSG-A-b11x"})
    relay(ctx)
    assert len([n for n in notes(ctx, sid) if n["channel"] == "driver_chat"]) == 6 and len(chat_texts(ctx, sid)) == before


# ------------------------------------------------------------------------------------------------ consignee

def test_consignee_message_has_tracking_id_and_never_driver_truck_priority(ctx):
    (sid,) = ctx.w.shipments(1)
    add_customer(ctx, sid)
    tracking.set_provider(lambda conn, s: "TRK-ABCD-2345")
    claim = ctx.booked(sid, 9)  # book_initial writes BOOKING_CONFIRMED (CONFIRMED by ops/planner)
    mail = FakeEmailChannel()
    rep = relay(ctx, channels={"driver_chat": DriverChatChannel(), "consignee_email": mail})
    assert rep.errors == [] and len(mail.sent) == 1
    _, ref, subject, body = mail.sent[0]
    assert "TRK-ABCD-2345" in body and "confirmed" in body
    blob = (subject + body + ref).lower()
    for forbidden in ("drv-", "veh-", "reg-", "driver", "truck", "priority", "normal", "escalat", claim.lower()):
        assert forbidden not in blob, forbidden


def test_consignee_gets_no_requested_or_held_windows_and_no_id_when_not_issued(ctx):
    (sid,) = ctx.w.shipments(1)
    add_customer(ctx, sid)
    ctx.requested(sid, 9)
    mail = FakeEmailChannel()
    relay(ctx, channels={"driver_chat": DriverChatChannel(), "consignee_email": mail})
    assert mail.sent == []  # nothing for a REQUESTED booking
    enqueue(ctx, "ORDER_CANCELLED", sid, aggregate="shipment", agg_id=sid)
    relay(ctx, channels={"driver_chat": DriverChatChannel(), "consignee_email": mail})
    assert len(mail.sent) == 1 and "TRK-" not in mail.sent[0][3]  # no id issued yet (B13 hook returns None)


# ------------------------------------------------------------------------------------------------ exactly once

def test_two_relays_in_parallel_send_every_recipient_once(ctx):
    sids = ctx.w.shipments(50)
    for sid in sids:
        enqueue(ctx, "DRIVER_SEND_TO_DOCK", sid, {"dock_code": "D1"})
    barrier, reports, errors = threading.Barrier(2), [], []

    def run():
        try:
            barrier.wait(timeout=10)
            reports.append(relay_once(ctx.e, ctx.c, ctx.s, channels={"driver_chat": DriverChatChannel()}))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    ts = [threading.Thread(target=run) for _ in range(2)]
    [t.start() for t in ts]
    [t.join(timeout=120) for t in ts]
    assert not errors and not any(r.errors for r in reports)
    assert sum(r.sent for r in reports) >= 50  # every other row of the shared database may be taken too
    for sid in sids:
        assert [o["status"] for o in outbox_rows(ctx, sid)] == ["DELIVERED"]
        assert len(notes(ctx, sid)) == 1 and notes(ctx, sid)[0]["status"] == "SENT"
        assert len(chat_texts(ctx, sid)) == 1
    assert ctx.w.count("usage_events", "unit = 'NOTIFICATION_MESSAGE' AND shipment_id = ANY(:s)", s=sids) == 50


def test_crash_between_send_and_status_update_never_resends(ctx):
    (sid,) = ctx.w.shipments(1)
    oid = enqueue(ctx, "DRIVER_SEND_TO_DOCK", sid, {"dock_code": "D1"})
    # the first pass sent and recorded SENT, then died before closing the outbox row
    relay(ctx)
    with ctx.e.begin() as c:
        c.execute(text("UPDATE outbox SET status = 'PENDING', delivered_at = NULL WHERE id = :i"), {"i": oid})
    counting = FailingChannel(DriverChatChannel(), failures=0)
    rep = relay(ctx, channels={"driver_chat": counting})
    assert counting.calls == 0 and rep.sent == 0 and rep.delivered >= 1
    assert len(chat_texts(ctx, sid)) == 1 and len(notes(ctx, sid)) == 1
    assert outbox_rows(ctx, sid)[0]["status"] == "DELIVERED"


def test_crash_after_chat_write_before_notification_row_does_not_duplicate_the_chat_message(ctx):
    (sid,) = ctx.w.shipments(1)
    oid = enqueue(ctx, "DRIVER_SEND_TO_DOCK", sid, {"dock_code": "D1"})
    relay(ctx)
    with ctx.e.begin() as c:  # lose the notification record and reopen the row: only the chat message remains
        c.execute(text("DELETE FROM notifications WHERE outbox_id = :i"), {"i": oid})
        c.execute(text("UPDATE outbox SET status = 'PENDING', delivered_at = NULL WHERE id = :i"), {"i": oid})
    relay(ctx)
    assert len(chat_texts(ctx, sid)) == 1 and len(notes(ctx, sid)) == 1


# ------------------------------------------------------------------------------------------------ failures

def test_forced_failure_retries_with_backoff_then_dead_and_one_e7(ctx):
    (sid,) = ctx.w.shipments(1)
    oid = enqueue(ctx, "DRIVER_SEND_TO_DOCK", sid, {"dock_code": "D1"})
    failing = {"driver_chat": FailingChannel(DriverChatChannel())}
    backoff = ctx.s.notify_backoff_s
    for attempt in range(1, ctx.s.notify_max_attempts):
        rep = relay(ctx, channels=failing)
        row = outbox_rows(ctx, sid)[0]
        assert rep.retried >= 1 and row["status"] == "PENDING" and row["attempts"] == attempt
        assert row["available_at"] == ctx.c.now() + timedelta(seconds=backoff[min(attempt - 1, len(backoff) - 1)])
        assert relay(ctx, channels=failing).retried == 0  # not due yet: nothing happens
        ctx.c.set(row["available_at"])
    rep = relay(ctx, channels=failing)
    row = outbox_rows(ctx, sid)[0]
    assert rep.dead >= 1 and row["status"] == "DEAD" and row["attempts"] == ctx.s.notify_max_attempts
    esc = ctx.w.q("SELECT * FROM escalations WHERE shipment_id = :s AND trigger_code = 'E7'", s=sid)
    assert len(esc) == 1 and esc[0]["dedupe_key"] == f"E7:OUTBOX:{oid}"
    facts = esc[0]["handoff"]["facts"]
    assert facts["event_type"] == "DRIVER_SEND_TO_DOCK" and facts["channels"] == ["driver_chat"]
    assert "proceed" not in json.dumps(esc[0]["handoff"])  # no message text
    relay(ctx, channels=failing)  # DEAD rows are never taken again
    assert len(ctx.w.q("SELECT 1 FROM escalations WHERE shipment_id = :s AND trigger_code = 'E7'", s=sid)) == 1
    assert chat_texts(ctx, sid) == []


def test_a_retry_that_succeeds_delivers_and_clears_the_failure(ctx):
    (sid,) = ctx.w.shipments(1)
    enqueue(ctx, "DRIVER_SEND_TO_DOCK", sid, {"dock_code": "D1"})
    flaky = {"driver_chat": FailingChannel(DriverChatChannel(), failures=1)}
    assert relay(ctx, channels=flaky).retried >= 1
    ctx.c.set(ctx.c.now() + timedelta(seconds=ctx.s.notify_backoff_s[0]))
    assert relay(ctx, channels=flaky).delivered >= 1
    n = notes(ctx, sid)
    assert len(n) == 1 and n[0]["status"] == "SENT" and n[0]["attempt"] == 2 and n[0]["error_code"] is None
    assert outbox_rows(ctx, sid)[0]["status"] == "DELIVERED" and len(chat_texts(ctx, sid)) == 1


# ------------------------------------------------------------------------------------------------ metering

def test_one_usage_event_per_attempt_with_shipment_id_and_no_text(ctx):
    (sid,) = ctx.w.shipments(1)
    enqueue(ctx, "DRIVER_SEND_TO_DOCK", sid, {"dock_code": "D1"})
    flaky = {"driver_chat": FailingChannel(DriverChatChannel(), failures=1)}
    relay(ctx, channels=flaky)
    ctx.c.set(ctx.c.now() + timedelta(seconds=ctx.s.notify_backoff_s[0]))
    relay(ctx, channels=flaky)
    rows = ctx.w.q("SELECT * FROM usage_events WHERE shipment_id = :s AND unit = 'NOTIFICATION_MESSAGE' ORDER BY id", s=sid)
    assert [r["attributes"]["status"] for r in rows] == ["FAILED", "SENT"]
    assert all(r["channel"] == "driver_chat" and r["component"] == "notify" for r in rows)
    blob = json.dumps([dict(r) for r in rows], default=str).lower()
    assert "proceed" not in blob and "dock" not in blob and "driver:" not in blob


def test_relay_spans_carry_the_shipment_id(ctx):
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from setuhaul.tracing import configure_tracing

    exporter = InMemorySpanExporter()
    configure_tracing(exporter)
    try:
        (sid,) = ctx.w.shipments(1)
        enqueue(ctx, "DRIVER_SEND_TO_DOCK", sid, {"dock_code": "D1"})
        exporter.clear()
        relay(ctx)
        spans = [s for s in exporter.get_finished_spans() if s.attributes.get("shipment_id") == sid]
        names = {s.name for s in spans}
        assert {"notify.deliver", "notify.send"} <= names
        root = next(s for s in exporter.get_finished_spans() if s.name == "relay.pass")
        assert root.parent is None and root.attributes["kind"] == "relay"
    finally:
        configure_tracing(None)


def test_run_relay_forever_one_pass(ctx):
    (sid,) = ctx.w.shipments(1)
    enqueue(ctx, "DRIVER_SEND_TO_DOCK", sid, {"dock_code": "D1"})
    assert run_relay_forever(ctx.e, ctx.s, clock=ctx.c, max_passes=1) == 1
    assert outbox_rows(ctx, sid)[0]["status"] == "DELIVERED"
