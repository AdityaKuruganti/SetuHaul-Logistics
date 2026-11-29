"""Shipment page panel "Delivery and truck exit": official steps, next-step button, Mark delivered, ops-only catch-up form,
and the Board's "Delivery..." shortcut. Marked `browser` (Playwright)."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from setuhaul import capacity as cap
from setuhaul.facility import FacilityActor, record_step
from tests.capacity_fixtures import NOW, OPS_ACTOR, ist, key

pytestmark = pytest.mark.browser


@pytest.fixture
def login(ops_user, live_url):
    def go(page, role="OPS", facility_id=None):
        username, password = ops_user(role, facility_id)
        page.goto(f"{live_url}/app/login")
        page.get_by_test_id("login-username").fill(username)
        page.get_by_test_id("login-password").fill(password)
        page.get_by_test_id("login-submit").click()
        page.wait_for_url(re.compile(r"/app/(?!login)"))
    return go


@pytest.fixture
def booked(make_world, stack):
    """A world with one CONFIRMED booking at 09:00 and the stack clock at 12:00 (so past times can be entered)."""
    w = make_world(docks=2)
    (sid,) = w.shipments(1)
    r = cap.book_initial(w.engine, stack.clock, stack.settings, actor=OPS_ACTOR, idempotency_key=key("b"),
                         shipment_id=sid, start_slot_id=w.slot(0, 9))
    assert r.outcome == "CONFIRMED", r
    stack.clock.set(ist(12, 0))
    yield w, sid, r.claim_id
    stack.clock.set(NOW)


def claim_status(w, cid):
    return w.one("SELECT status FROM capacity_claims WHERE claim_id = :c", c=cid)["status"]


def record_until(w, stack, sid, last):
    """Tap steps through the service up to and including `last`, at 09:00 (the stack clock is moved and restored)."""
    order = ["GATE_IN", "SEND_TO_DOCK", "DOCK_IN", "UNLOAD_START", "UNLOAD_END", "GATE_OUT"]
    stack.clock.set(ist(9, 0))
    for name in order[:order.index(last) + 1]:
        out = record_step(w.engine, stack.clock, stack.settings, actor=FacilityActor("1", "OPS"), shipment_id=sid,
                          step=name, idempotency_key=key("st"))
        assert out.outcome == "RECORDED", out
        stack.clock.advance(minutes=2)
    stack.clock.set(ist(12, 0))


def test_panel_shows_steps_and_the_next_step_button(page, login, live_url, booked):
    w, sid, cid = booked
    login(page)
    page.goto(f"{live_url}/app/ops/shipment.html?id={sid}")
    panel = page.get_by_test_id("facility-panel")
    expect(panel).to_contain_text("Delivery and truck exit")
    expect(panel.locator("tbody tr")).to_have_count(6)
    expect(panel.locator('tr[data-step="GATE_IN"]')).to_contain_text("not recorded")
    expect(panel.get_by_test_id("panel-next-step")).to_have_text("Gate in")
    expect(panel.get_by_test_id("catchup")).to_have_count(1)
    panel.get_by_test_id("panel-next-step").click()
    expect(panel.locator('tr[data-step="GATE_IN"]')).to_contain_text("OPS_MANUAL")
    expect(panel.get_by_test_id("panel-next-step")).to_have_text(re.compile("Send to dock"))
    expect(panel.get_by_test_id("panel-undo")).to_be_visible()


def test_mark_delivered_completes_the_booking(page, login, live_url, booked, stack):
    w, sid, cid = booked
    record_until(w, stack, sid, "UNLOAD_START")
    login(page)
    page.goto(f"{live_url}/app/ops/shipment.html?id={sid}")
    panel = page.get_by_test_id("facility-panel")
    # a driver report sits apart from the official record and is labelled
    expect(panel.get_by_test_id("mark-delivered")).to_have_text("Mark delivered (unload done)")
    with page.expect_response(lambda r: r.url.endswith("/facility/steps")) as resp:
        panel.get_by_test_id("mark-delivered").click()
    assert resp.value.status == 200
    expect(page.locator("dl.kv").first).to_contain_text("COMPLETED")
    assert claim_status(w, cid) == "COMPLETED"
    expect(panel.get_by_test_id("truck-left")).to_have_text("Truck left the facility")
    panel.get_by_test_id("truck-left").click()
    expect(panel.get_by_test_id("panel-finished")).to_be_visible()
    expect(panel.get_by_test_id("catchup")).to_have_count(0)


def test_catch_up_records_the_missing_steps(page, login, live_url, booked):
    w, sid, cid = booked
    login(page, "OPS_LEAD")
    page.goto(f"{live_url}/app/ops/shipment.html?id={sid}")
    panel = page.get_by_test_id("facility-panel")
    panel.get_by_test_id("catchup").locator("summary").click()
    panel.get_by_test_id("catchup-target").select_option("UNLOAD_END")
    panel.get_by_test_id("catchup-time").fill("2026-08-10T10:30")
    panel.get_by_test_id("catchup-reason").fill("gate tablet was offline")
    with page.expect_response(lambda r: r.url.endswith("/steps/catch-up")) as resp:
        panel.get_by_test_id("catchup-submit").click()
    assert resp.value.status == 200
    expect(page.locator("dl.kv").first).to_contain_text("COMPLETED")
    expect(panel.locator("tr[data-done='1']")).to_have_count(5)
    expect(panel.locator('tr[data-step="UNLOAD_END"]')).to_contain_text("late entry")
    assert claim_status(w, cid) == "COMPLETED"
    expect(panel.get_by_test_id("truck-left")).to_be_visible()


def test_catch_up_needs_a_reason_and_a_valid_time(page, login, live_url, booked):
    w, sid, cid = booked
    login(page)
    page.goto(f"{live_url}/app/ops/shipment.html?id={sid}")
    panel = page.get_by_test_id("facility-panel")
    panel.get_by_test_id("catchup").locator("summary").click()
    panel.get_by_test_id("catchup-time").fill("2026-08-10T13:30")  # in the future (the stack clock is 12:00)
    panel.get_by_test_id("catchup-reason").fill("typo")
    with page.expect_response(lambda r: r.url.endswith("/steps/catch-up")) as resp:
        panel.get_by_test_id("catchup-submit").click()
    assert resp.value.status == 422
    expect(page.get_by_test_id("flash").first).to_contain_text("not in the future")
    assert claim_status(w, cid) == "CONFIRMED"


def test_staff_cannot_use_catch_up(page, login, live_url, booked):
    """STAFF cannot open the ops shipment page, and the api refuses the catch-up command with 403."""
    w, sid, cid = booked
    login(page, "STAFF", w.facility_id)
    page.goto(f"{live_url}/app/ops/shipment.html?id={sid}")
    expect(page.get_by_test_id("catchup")).to_have_count(0)
    status = page.evaluate("""async (sid) => {
      const csrf = (document.cookie.match(/csrf[^=]*=([^;]+)/) || [])[1] || "";
      const r = await fetch("/api/v1/ops/facility/steps/catch-up", {method: "POST", credentials: "same-origin",
        headers: {"Content-Type": "application/json", "Idempotency-Key": "k-staff-catch-1", "X-CSRF-Token": csrf},
        body: JSON.stringify({shipment_id: sid, target_step: "UNLOAD_END", event_ts: "2026-08-10T04:00:00Z", reason: "x"})});
      return r.status; }""", sid)
    assert status == 403
    assert claim_status(w, cid) == "CONFIRMED"


def test_board_delivery_shortcut_opens_the_panel(page, login, live_url, booked):
    w, sid, cid = booked
    login(page)
    row = page.locator(f'[data-testid="board-row"][data-shipment="{sid}"]')
    row.get_by_test_id("row-delivery").click()
    page.wait_for_url(re.compile(r"shipment\.html\?id=.*#delivery"))
    expect(page.get_by_test_id("facility-panel")).to_be_visible()
    expect(page.get_by_test_id("facility-panel")).to_be_in_viewport()
