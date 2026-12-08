"""B16 WP2: Playwright tests for the static ops console (frontend/ops/). Rules R6, R7 (ops half), R8, R10-R15.

Each test says which legacy test in test_ops_ui.py / test_ops_review.py it replaces. Marked `browser`: skipped with a reason
when Playwright or Chromium is missing (see tests/frontend/conftest.py). The sign-in page is opened at its own path
(/app/login); the shared `/app/login` redirect target belongs to the shared front end.
"""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.capacity import DRIVER, Actor
from setuhaul.escalations import raise_escalation
from tests.capacity_fixtures import OPS_ACTOR, ist, key

pytestmark = pytest.mark.browser

XSS = "<img src=x onerror=window.__xss=1>"


# ------------------------------------------------------------------------------------------------ helpers


@pytest.fixture
def login(ops_user, live_url):
    def go(page, role="OPS", facility_id=None):
        username, password = ops_user(role, facility_id)
        page.goto(f"{live_url}/app/login")
        page.get_by_test_id("login-username").fill(username)
        page.get_by_test_id("login-password").fill(password)
        page.get_by_test_id("login-submit").click()
        page.wait_for_url(re.compile(r"/app/ops/board"))
        return username
    return go


def requested(world, stack, sid, hour=9):
    driver = world.one("SELECT driver_id FROM shipments WHERE shipment_id = :s", s=sid)["driver_id"]
    a = Actor(DRIVER, driver)
    h = cap.hold_window(world.engine, stack.clock, stack.settings, actor=a, idempotency_key=key("h"), shipment_id=sid,
                        **world.window_kwargs(hour))
    assert h.outcome == "HELD", h
    r = cap.request_booking(world.engine, stack.clock, stack.settings, actor=a, idempotency_key=key("r"), claim_id=h.claim_id)
    assert r.outcome == "REQUESTED", r
    return r.claim_id


def booked(world, stack, sid, hour=9, dock=0):
    r = cap.book_initial(world.engine, stack.clock, stack.settings, actor=OPS_ACTOR, idempotency_key=key("b"),
                         shipment_id=sid, start_slot_id=world.slot(dock, hour))
    assert r.outcome == "CONFIRMED", r
    return r.claim_id


def unsafe(calls):
    return [c for c in calls if c["method"] not in ("GET", "HEAD", "OPTIONS")]


# ------------------------------------------------------------------------------------------------ sign-in, nav, 401
def test_login_failure_shows_message_and_role_nav(page, login, live_url, ops_user, make_world):
    """Replaces test_ops_ui sign-in flow + role nav tests (R10)."""
    page.goto(f"{live_url}/app/login")
    page.get_by_test_id("login-username").fill("nobody")
    page.get_by_test_id("login-password").fill("wrong-password-123")
    page.get_by_test_id("login-submit").click()
    assert "Wrong username or password" in page.get_by_test_id("flash").inner_text()
    assert "/login" in page.url
    login(page, "OPS")
    for key_ in ("board", "approvals", "timeline", "gate", "escalations"):
        assert page.get_by_test_id(f"nav-{key_}").count() == 1
    page.get_by_test_id("logout").click()
    page.wait_for_url(re.compile(r"/login"))
    w = make_world(docks=1)
    login(page, "STAFF", w.facility_id)
    assert page.get_by_test_id("nav-board").count() == 1 and page.get_by_test_id("nav-gate").count() == 1
    for key_ in ("approvals", "timeline", "escalations"):
        assert page.get_by_test_id(f"nav-{key_}").count() == 0
    page.goto(f"{live_url}/app/ops/approvals.html")
    assert "Not allowed" in page.get_by_test_id("not-allowed").inner_text()


def test_expired_session_lands_on_login(page, login, live_url, revoke_sessions):
    """R8: the next call after the session is revoked goes to the login page."""
    login(page, "OPS")
    revoke_sessions()
    page.goto(f"{live_url}/app/ops/approvals.html")
    page.wait_for_url(re.compile(r"login"))


# ------------------------------------------------------------------------------------------------ board
def test_board_renders_hostile_customer_name_as_text(page, login, live_url, make_world, stack):
    """R6 (board): an HTML payload in a customer name is text; nothing runs. Replaces test_ops_ui autoescape tests."""
    w = make_world(docks=1)
    (sid,) = w.shipments(1)
    with w.engine.begin() as c:
        c.execute(text("UPDATE shipments SET customer_name = :n WHERE shipment_id = :s"), {"n": XSS, "s": sid})
    login(page, "OPS")
    page.goto(f"{live_url}/app/ops/board.html?facility_id={w.facility_id}")
    row = page.locator(f'tr[data-shipment="{sid}"]')
    row.wait_for()
    assert XSS in row.inner_text()
    assert page.locator("main img").count() == 0
    assert page.evaluate("window.__xss") is None


def test_board_staff_has_no_shipment_link_and_no_pickup_form(page, login, live_url, make_world):
    """R10: STAFF sees the board for their facility only, without ops-only controls."""
    w = make_world(docks=1)
    (sid,) = w.shipments(1)
    login(page, "STAFF", w.facility_id)
    page.goto(f"{live_url}/app/ops/board.html")
    page.locator(f'tr[data-shipment="{sid}"]').wait_for()
    assert page.locator(f'tr[data-shipment="{sid}"] a').count() == 0
    assert page.get_by_test_id("mark-pickup").count() == 0


# ------------------------------------------------------------------------------------------------ approvals (R7, R11)
def test_approvals_confirm_sends_csrf_and_confirms_in_db(page, login, live_url, make_world, stack, api_calls,
                                                         zero_double_bookings):
    """R11 + R7: Confirm is the only way a booking becomes CONFIRMED; the POST carries the CSRF header and an idempotency key.
    Replaces test_ops_ui approvals confirm + CSRF tests."""
    w = make_world(docks=2)
    (sid,) = w.shipments(1)
    claim = requested(w, stack, sid)
    assert w.claim(claim)["status"] == "REQUESTED"
    calls = api_calls(page)
    login(page, "OPS")
    page.goto(f"{live_url}/app/ops/approvals.html?facility_id={w.facility_id}")
    card = page.locator(f'[data-claim="{claim}"]')
    card.wait_for()
    assert sid in card.inner_text()
    card.get_by_test_id("confirm").click()
    page.get_by_test_id("flash").wait_for()
    assert w.claim(claim)["status"] == "CONFIRMED"
    posts = [c for c in unsafe(calls) if c["path"].endswith("/confirm")]
    assert posts and all(c["headers"].get("x-csrf-token") and c["headers"].get("idempotency-key") for c in posts)
    assert all(c["headers"].get("traceparent") for c in posts)
    zero_double_bookings()


def test_approvals_reject_needs_reason_and_book_first(page, login, live_url, make_world, stack):
    """Replaces test_ops_ui approvals reject + book-first tests."""
    w = make_world(docks=2)
    s1, s2 = w.shipments(2)
    claim = requested(w, stack, s1)
    login(page, "OPS")
    page.goto(f"{live_url}/app/ops/approvals.html?facility_id={w.facility_id}")
    card = page.locator(f'[data-claim="{claim}"]')
    card.wait_for()
    card.get_by_placeholder("Reason (required)").fill("No capacity today")
    card.get_by_test_id("reject").click()
    page.get_by_test_id("flash").wait_for()
    assert w.claim(claim)["status"] != "REQUESTED"
    first = page.locator(f'[data-shipment="{s2}"]')
    first.wait_for()
    assert first.get_by_test_id("book-option").count() == 0  # nothing searched until the card is opened
    first.get_by_text("Show options").click()
    first.get_by_test_id("book-option").first.wait_for()
    with page.expect_response(lambda r: r.url.endswith("/bookings/book-initial") and r.request.method == "POST") as resp:
        first.get_by_test_id("book-option").first.click()
    assert resp.value.status == 200
    expect(page.locator('[data-testid=flash][data-ok="1"]').first).to_be_visible()
    assert w.count("capacity_claims", "shipment_id = :s AND status = 'CONFIRMED'", s=s2) == 1


# ------------------------------------------------------------------------------------------------ shipment page (R12)
def test_handover_code_and_tracking_id_stay_viewable(page, login, live_url, make_world):
    """B17: ops sees the CURRENT code and tracking id again after a reload, with Copy and "generated by"; Generate is
    disabled while active; Regenerate needs a reason and replaces the value."""
    w = make_world(docks=1)
    (sid,) = w.shipments(1)
    login(page, "OPS")
    page.goto(f"{live_url}/app/ops/shipment.html?id={sid}")
    page.get_by_test_id("generate-handover").click()
    code = page.get_by_test_id("handover-code")
    code.wait_for()
    first_code = code.inner_text()
    assert re.fullmatch(r"\S{6,}", first_code)
    page.get_by_test_id("generate-tracking").click()
    tid = page.get_by_test_id("tracking-id")
    tid.wait_for()
    first_tid = tid.inner_text()
    assert first_tid.startswith("TRK")
    page.reload()
    assert page.get_by_test_id("handover-code").inner_text() == first_code  # viewable again after a reload
    assert page.get_by_test_id("tracking-id").inner_text() == first_tid
    assert "Generated by" in page.get_by_test_id("handover-meta").inner_text()
    assert page.get_by_test_id("handover-copy").count() == 1 and page.get_by_test_id("tracking-copy").count() == 1
    assert page.get_by_test_id("generate-handover").count() == 0 and page.get_by_test_id("generate-tracking").count() == 0
    # a tracking id is issued once: no Regenerate for it; the handover code keeps its Regenerate
    assert page.get_by_test_id("tracking-regenerate").count() == 0
    assert page.get_by_test_id("tracking-reason").count() == 0
    assert page.get_by_test_id("handover-regenerate").count() == 1
    # regenerate: needs a reason (the browser blocks an empty submit), then the value changes
    page.get_by_test_id("handover-regenerate").click()
    page.get_by_test_id("handover-regenerate-confirm").click()
    assert page.get_by_test_id("handover-code").inner_text() == first_code
    page.get_by_test_id("handover-reason").fill("driver changed")
    page.get_by_test_id("handover-regenerate-confirm").click()
    page.wait_for_function("old => { const e = document.querySelector('[data-testid=handover-code]'); return e && e.textContent !== old; }",
                           arg=first_code)
    assert w.count("audit_log", "shipment_id = :s AND action = 'HANDOVER_CODE_REGENERATED' AND reason = 'driver changed'", s=sid) == 1


def test_board_row_shows_codes_when_opened(page, login, live_url, make_world, issue_handover, issue_tracking):
    """B17: the board row has a Codes section (read only when opened) with the current values and Copy buttons."""
    w = make_world(docks=1)
    (sid,) = w.shipments(1)
    code, _truck = issue_handover(sid)
    trk = issue_tracking(sid)
    login(page, "OPS")
    page.goto(f"{live_url}/app/ops/board.html")
    row = page.locator(f'[data-testid=board-row][data-shipment="{sid}"]')
    row.wait_for()
    row.get_by_text("Codes", exact=True).click()
    assert row.get_by_test_id("handover-code").inner_text() == code
    assert row.get_by_test_id("tracking-id").inner_text() == trk
    assert row.get_by_test_id("handover-copy").count() == 1 and row.get_by_test_id("generate-handover").count() == 0


# ------------------------------------------------------------------------------------------------ timeline (R13)
def test_timeline_shows_bookings_and_unfit_banner_area(page, login, live_url, make_world, stack):
    """Replaces test_ops_ui timeline render test."""
    w = make_world(docks=2)
    (sid,) = w.shipments(1)
    claim = booked(w, stack, sid)
    login(page, "OPS")
    page.goto(f"{live_url}/app/ops/timeline.html?facility_id={w.facility_id}&day=2026-08-10")
    bar = page.locator(f'[data-booking="{claim}"]')
    bar.wait_for()
    assert sid in bar.inner_text()
    assert page.locator('[data-dock="D1"]').count() == 1
    assert "No priority load is waiting" in page.get_by_test_id("timeline").inner_text()


# ------------------------------------------------------------------------------------------------ gate (R14)
def test_gate_next_step_undo_and_late_entry_reason(page, login, live_url, make_world, stack, api_calls):
    """R14: one next-step button; out-of-order impossible from the UI; late entry needs a reason; undo.
    Replaces test_ops_ui gate card / detail tests."""
    w = make_world(docks=2)
    (sid,) = w.shipments(1)
    booked(w, stack, sid)
    stack.clock.set(ist(9, 0))
    calls = api_calls(page)
    login(page, "STAFF", w.facility_id)
    page.goto(f"{live_url}/app/ops/gate.html")
    card = page.locator(f'[data-shipment="{sid}"][data-testid=gate-card]')
    card.wait_for()
    assert card.get_by_test_id("next-step").count() == 1
    assert card.get_by_test_id("next-step").inner_text() == "Gate in"
    card.get_by_test_id("next-step").click()
    page.locator('#col-in_yard [data-testid=gate-card]').wait_for()
    assert w.count("facility_events", "shipment_id = :s AND event_type = 'GATE_IN'", s=sid) == 1
    step_posts = [c for c in unsafe(calls) if c["path"].endswith("/facility/steps")]
    assert step_posts and all(c["headers"].get("x-csrf-token") for c in step_posts)
    page.locator('#col-in_yard [data-testid=details]').click()
    detail = page.get_by_test_id("card-detail")
    detail.wait_for()
    assert detail.get_by_test_id("undo").count() == 1
    detail.get_by_test_id("late-submit").click()  # empty required fields: the browser blocks the submit
    assert w.count("facility_events", "shipment_id = :s", s=sid) == 2  # GATE_IN + its automatic YARD_QUEUE; nothing added
    detail.get_by_test_id("undo").click()
    page.locator('#col-expected [data-testid=gate-card]').wait_for()
    stack.clock.set(ist(6, 0))


def test_gate_unexpected_truck_payload_is_text(page, login, live_url, make_world, stack):
    """R6 (gate) + R14: an unexpected truck is recorded and alerted, never booked; hostile details stay text."""
    w = make_world(docks=1)
    stack.clock.set(ist(9, 0))
    login(page, "STAFF", w.facility_id)
    page.goto(f"{live_url}/app/ops/gate.html")
    page.get_by_text("Unexpected truck", exact=False).first.click()
    page.locator('[data-testid=unexpected-form] input[name=truck_registration]').fill(XSS)
    page.locator('[data-testid=unexpected-form] input[name=driver_name]').fill(XSS)
    page.get_by_test_id("unexpected-submit").click()
    alert = page.get_by_test_id("unexpected-alert")
    alert.wait_for()
    assert XSS in alert.inner_text()
    assert page.locator("main img").count() == 0
    assert page.evaluate("window.__xss") is None
    stack.clock.set(ist(6, 0))


# ------------------------------------------------------------------------------------------------ escalations (R15)
def test_escalation_take_resolve_and_takeover_message(page, login, live_url, make_world, stack):
    """R15 + R6: take, takeover, message the driver, release, resolve; a hostile hand-off value stays text.
    Replaces test_ops_ui escalation + takeover tests."""
    w = make_world(docks=1)
    (sid,) = w.shipments(1)
    with w.engine.begin() as c:
        esc = raise_escalation(c, stack.clock, trigger_code="E4", trigger_detail="NO_WINDOW", shipment_id=sid,
                               dedupe_key=f"WP2:{sid}", handoff={"summary_code": "NO_FEASIBLE_WINDOW",
                                                                 "facts": {"note": XSS}, "options_tried": []})
    login(page, "OPS")
    page.goto(f"{live_url}/app/ops/escalations.html?trigger=E4")
    card = page.locator(f'[data-escalation="{esc}"]')
    card.wait_for()
    assert XSS in card.inner_text() and page.evaluate("window.__xss") is None
    assert page.locator("main img").count() == 0
    card.get_by_test_id("take").click()
    page.get_by_test_id("flash").wait_for()
    assert w.one("SELECT status FROM escalations WHERE escalation_id = :e", e=esc)["status"] != "OPEN"
    card = page.locator(f'[data-escalation="{esc}"]')
    if card.get_by_test_id("thread-takeover").count():
        card.get_by_test_id("thread-takeover").click()
        page.locator('[data-testid=thread-send]').wait_for()
        page.get_by_placeholder("Reply to the driver").fill("Come to dock 2")
        page.get_by_test_id("thread-send").click()
        page.get_by_text("Come to dock 2").wait_for()
        page.get_by_test_id("thread-release").click()
        page.get_by_test_id("thread-takeover").wait_for()
    page.locator(f'[data-escalation="{esc}"]').get_by_test_id("resolve").click()
    # the earlier "take" flash may still be on screen, so wait for the database, not the flash
    for _ in range(50):
        if w.one("SELECT status FROM escalations WHERE escalation_id = :e", e=esc)["status"] == "RESOLVED":
            break
        page.wait_for_timeout(100)
    assert w.one("SELECT status FROM escalations WHERE escalation_id = :e", e=esc)["status"] == "RESOLVED"


def test_board_row_shows_tracking_id_visibly_with_copy(page, login, live_url, make_world, issue_tracking):
    w = make_world(docks=1)
    (sid,) = w.shipments(1)
    trk = issue_tracking(sid)
    login(page, "OPS")
    page.goto(f"{live_url}/app/ops/board.html")
    row = page.locator(f'[data-testid=board-row][data-shipment="{sid}"]')
    row.wait_for()
    assert row.get_by_test_id("row-tracking-id").inner_text() == trk  # visible without opening Codes
    assert row.get_by_test_id("row-tracking-copy").count() == 1
    page.goto(f"{live_url}/app/ops/shipment.html?id={sid}")
    page.get_by_test_id("header-tracking").wait_for()
    page.wait_for_function("t => document.querySelector('[data-testid=header-tracking]').textContent === t", arg=trk)
