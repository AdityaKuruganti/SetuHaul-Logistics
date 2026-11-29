"""'Suggest best slot' and 'Choose slots manually' in the ops console (approvals book-first card and shipment page).
Suggesting reserves nothing; the Book button is ops's confirmation."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from setuhaul import capacity as cap
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from tests.capacity_fixtures import NOW, OPS_ACTOR, key

pytestmark = pytest.mark.browser


@pytest.fixture
def login(ops_user, live_url):
    def go(page, role="OPS"):
        username, password = ops_user(role, None)
        page.goto(f"{live_url}/app/login")
        page.get_by_test_id("login-username").fill(username)
        page.get_by_test_id("login-password").fill(password)
        page.get_by_test_id("login-submit").click()
        page.wait_for_url(re.compile(r"/app/ops/board"))
    return go


def claims(w, sid):
    return w.count("capacity_claims", "shipment_id = :s AND status = 'CONFIRMED'", s=sid)


def test_approvals_card_suggest_reserves_nothing_then_book(page, login, live_url, make_world):
    w = make_world(docks=2)
    (sid,) = w.shipments(1)
    login(page)
    page.goto(f"{live_url}/app/ops/approvals.html?facility_id={w.facility_id}")
    card = page.locator(f'[data-shipment="{sid}"]')
    card.get_by_test_id("suggest-btn").click()
    opts = card.get_by_test_id("suggest-option")
    opts.first.wait_for()
    assert opts.count() >= 2
    expect(card.get_by_test_id("best-badge")).to_have_count(1)
    expect(opts.first).to_contain_text("earliest feasible")
    expect(opts.first).to_contain_text("1 slot")
    assert w.count("capacity_claims", "shipment_id = :s", s=sid) == 0  # nothing reserved by suggesting
    with page.expect_response(lambda r: r.url.endswith("/bookings/book-initial")) as resp:
        opts.first.get_by_test_id("book-suggested").click()
    assert resp.value.status == 200 and resp.value.request.headers.get("idempotency-key")
    assert claims(w, sid) == 1


def test_shipment_page_suggest_manual_run_and_taken_slot(page, login, live_url, make_world):
    w = make_world(docks=1)
    a, b = w.shipments(2)
    login(page)
    page.goto(f"{live_url}/app/ops/shipment.html?id={a}")
    page.get_by_test_id("suggest-btn").click()
    page.get_by_test_id("suggest-option").first.wait_for()
    # somebody else takes the best slot first: the click is refused and the list refreshes with a message
    best = page.get_by_test_id("suggest-option").first.get_attribute("data-slot")
    r = cap.book_initial(w.engine, FakeClock(NOW), Settings(), actor=OPS_ACTOR, idempotency_key=key("x"),
                         shipment_id=b, start_slot_id=best)
    assert r.outcome == "CONFIRMED", r
    page.get_by_test_id("book-suggested").first.click()
    expect(page.get_by_test_id("flash").first).to_contain_text("just taken")
    assert claims(w, a) == 0
    expect(page.get_by_test_id("suggest-option").first).not_to_have_attribute("data-slot", best)
    # manual picker: 3 consecutive slots
    page.get_by_test_id("manual-panel").locator("summary").click()
    page.get_by_test_id("manual-start").locator("option").first.wait_for(state="attached")
    page.get_by_test_id("manual-count").fill("3")
    expect(page.get_by_test_id("manual-preview")).to_contain_text("3 slots")
    page.get_by_test_id("manual-count").fill("3")
    with page.expect_response(lambda r: r.url.endswith("/bookings/book-initial")) as resp:
        page.get_by_test_id("manual-book").click()
    assert resp.value.status == 200
    assert claims(w, a) == 3
    expect(page.get_by_test_id("booking-window")).to_contain_text("3 slots")


def test_manual_too_short_shows_reason_and_no_feasible_shows_codes(page, login, live_url, make_world):
    w = make_world(docks=1)
    (long_,) = w.shipments(1, unload_min=200)  # needs 4 slots
    (late,) = w.shipments(1, eta_hour=23)
    login(page)
    page.goto(f"{live_url}/app/ops/shipment.html?id={long_}")
    page.get_by_test_id("suggest-btn").click()
    page.get_by_test_id("suggest-option").first.wait_for()
    page.get_by_test_id("manual-panel").locator("summary").click()
    page.get_by_test_id("manual-start").locator("option").first.wait_for(state="attached")
    expect(page.get_by_test_id("manual-count")).to_have_value("4")
    page.get_by_test_id("manual-count").fill("2")
    expect(page.get_by_test_id("manual-preview")).to_contain_text("api will refuse")
    page.get_by_test_id("manual-book").click()
    expect(page.get_by_test_id("flash").first).to_contain_text("UNLOAD_EXCEEDS_SLOT")
    assert claims(w, long_) == 0
    page.goto(f"{live_url}/app/ops/shipment.html?id={late}")
    page.get_by_test_id("suggest-btn").click()
    expect(page.get_by_test_id("suggest-none")).to_be_visible()
    assert page.get_by_test_id("suggest-reasons").locator("li").count() >= 1


def test_suggest_button_is_primary_and_booking_shows_confirmation_modify_and_cancel(page, login, live_url, make_world):
    w = make_world(docks=2)
    a, b = w.shipments(2)
    login(page)
    page.goto(f"{live_url}/app/ops/shipment.html?id={a}")
    btn = page.get_by_test_id("suggest-btn")
    expect(btn).to_have_class(re.compile(r"\bprimary\b"))          # highlighted before it is clicked
    expect(btn).not_to_have_class(re.compile(r"secondary"))
    expect(page.get_by_test_id("modify-booking")).to_have_count(0)  # nothing to modify yet
    btn.click()
    page.get_by_test_id("suggest-option").first.wait_for()
    expect(page.get_by_test_id("manual-panel").locator("summary")).to_be_visible()
    page.get_by_test_id("book-suggested").first.click()
    flash = page.get_by_test_id("flash").first
    expect(flash).to_contain_text("Booked:")
    expect(flash).to_contain_text("Confirmed by ops.")
    expect(flash).to_contain_text(re.compile(r"\d\d:\d\d–\d\d:\d\d · 1 slot"))
    expect(page.get_by_test_id("booking-window")).to_contain_text("CONFIRMED")
    expect(page.get_by_test_id("modify-booking")).to_be_visible()
    expect(page.get_by_test_id("cancel-booking")).to_be_visible()
    old = w.one("SELECT slot_id FROM capacity_claims WHERE shipment_id = :s AND status = 'CONFIRMED'", s=a)["slot_id"]

    # Modify: pick another run, the booking moves (old slot freed, one booking)
    page.get_by_test_id("modify-booking").click()
    page.get_by_test_id("suggest-option").first.wait_for()
    with page.expect_response(lambda r: r.url.endswith("/assign-dock")) as resp:
        page.get_by_test_id("book-suggested").first.click()
    assert resp.value.status == 200 and resp.value.request.headers.get("idempotency-key")
    expect(page.get_by_test_id("flash").first).to_contain_text("Confirmed by ops.")
    assert claims(w, a) == 1
    assert w.one("SELECT slot_id FROM capacity_claims WHERE shipment_id = :s AND status = 'CONFIRMED'", s=a)["slot_id"] != old
    expect(page.get_by_test_id("cancel-booking")).to_be_visible()

    # Cancel booking: a reason is required, then every slot is freed
    page.get_by_test_id("cancel-booking").click()
    page.get_by_test_id("cancel-confirm").click()
    assert claims(w, a) == 1                                          # blank reason: nothing happened
    page.get_by_test_id("cancel-reason").fill("Customer postponed")
    with page.expect_response(lambda r: r.url.endswith("/cancel")) as resp:
        page.get_by_test_id("cancel-confirm").click()
    assert resp.value.status == 200
    assert claims(w, a) == 0
    expect(page.get_by_test_id("booking-window")).to_have_text("")
    expect(page.get_by_test_id("suggest-btn")).to_be_visible()
