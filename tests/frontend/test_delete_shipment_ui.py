"""Delete shipment in the ops console: OPS and OPS_LEAD see the button, the confirm button is armed by typing the id,
success goes back to the board, a truck at the facility shows a warning and is deleted too. Marked `browser` (Playwright)."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect
from sqlalchemy import text

from tests.capacity_fixtures import OPS_ACTOR, key

pytestmark = pytest.mark.browser


@pytest.fixture
def login(ops_user, live_url):
    def go(page, role="OPS"):
        username, password = ops_user(role)
        page.goto(f"{live_url}/app/login")
        page.get_by_test_id("login-username").fill(username)
        page.get_by_test_id("login-password").fill(password)
        page.get_by_test_id("login-submit").click()
        page.wait_for_url(re.compile(r"/app/ops/board"))
        return username
    return go


def count(w, sid):
    return w.one("SELECT count(*) AS n FROM shipments WHERE shipment_id = :s", s=sid)["n"]


def test_ops_sees_the_delete_button_without_the_facility_warning(page, login, live_url, make_world):
    w = make_world()
    sid = w.shipments(1)[0]
    login(page, "OPS")
    page.goto(f"{live_url}/app/ops/shipment.html?id={sid}")
    expect(page.get_by_text(f"Shipment {sid}")).to_be_visible()
    expect(page.get_by_test_id("suggest-btn")).to_be_visible()  # the page has loaded
    page.get_by_test_id("delete-shipment").click()
    expect(page.get_by_test_id("delete-form")).to_be_visible()
    expect(page.get_by_test_id("delete-at-facility-warning")).to_be_hidden()


def test_lead_arms_by_typing_id_and_deleting_returns_to_the_board(page, login, live_url, make_world):
    w = make_world()
    sid, other = w.shipments(2)
    login(page, "OPS_LEAD")
    page.goto(f"{live_url}/app/ops/shipment.html?id={sid}")
    page.get_by_test_id("delete-shipment").click()
    confirm = page.get_by_test_id("delete-confirm")
    expect(confirm).to_be_disabled()
    page.get_by_test_id("delete-reason").fill("Stale test order")
    page.get_by_test_id("delete-confirm-id").fill(other)  # another id: still disabled
    expect(confirm).to_be_disabled()
    expect(page.get_by_test_id("delete-hint")).to_be_visible()  # says why the button is disabled
    page.get_by_test_id("delete-confirm-id").fill(sid.lower() + " ")  # case-insensitive, trimmed
    expect(confirm).to_be_enabled()
    expect(page.get_by_test_id("delete-hint")).to_be_hidden()
    page.get_by_test_id("delete-confirm-id").fill(sid)
    expect(confirm).to_be_enabled()
    # Keep closes the form and clears it
    page.get_by_test_id("delete-keep").click()
    expect(page.get_by_test_id("delete-form")).to_be_hidden()
    page.get_by_test_id("delete-shipment").click()
    expect(page.get_by_test_id("delete-confirm")).to_be_disabled()
    page.get_by_test_id("delete-reason").fill("Stale test order")
    page.get_by_test_id("delete-confirm-id").fill(sid)
    with page.expect_response(lambda r: r.url.endswith("/delete")) as resp:
        page.get_by_test_id("delete-confirm").click()
    assert resp.value.status == 200 and resp.value.request.headers.get("idempotency-key")
    page.wait_for_url(re.compile(r"/app/ops/board"))
    expect(page.get_by_test_id("flash").first).to_contain_text(f"Shipment {sid} deleted")
    assert count(w, sid) == 0 and count(w, other) == 1


def test_ops_sees_the_facility_warning_and_deletes_a_truck_at_the_gate(page, login, live_url, make_world):
    w = make_world()
    sid = w.shipments(1)[0]
    with w.engine.begin() as c:
        c.execute(text("UPDATE shipments SET current_status = 'AT_GATE' WHERE shipment_id = :s"), {"s": sid})
    login(page, "OPS")
    page.goto(f"{live_url}/app/ops/shipment.html?id={sid}")
    page.get_by_test_id("delete-shipment").click()
    warn = page.get_by_test_id("delete-at-facility-warning")
    expect(warn).to_be_visible()
    expect(warn).to_have_text("The truck is currently at the facility. Deleting removes its gate and dock record too.")
    page.get_by_test_id("delete-reason").fill("Wrong order")
    page.get_by_test_id("delete-confirm-id").fill(sid)
    with page.expect_response(lambda r: r.url.endswith("/delete")) as resp:
        page.get_by_test_id("delete-confirm").click()
    assert resp.value.status == 200
    page.wait_for_url(re.compile(r"/app/ops/board"))
    assert count(w, sid) == 0
