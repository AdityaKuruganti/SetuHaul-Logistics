"""Delete shipment from the ops Board: OPS and OPS_LEAD see a Delete button per row, deleting removes that row,
an open form survives a poll refresh. Marked `browser` (Playwright)."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect
from sqlalchemy import text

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


def row(page, sid):
    return page.locator(f'[data-testid="board-row"][data-shipment="{sid}"]')


def count(w, sid):
    return w.one("SELECT count(*) AS n FROM shipments WHERE shipment_id = :s", s=sid)["n"]


def test_ops_and_lead_see_a_delete_button_per_row(page, login, live_url, make_world):
    w = make_world()
    a, b = w.shipments(2)
    login(page, "OPS")
    expect(row(page, a).get_by_test_id("delete-shipment")).to_have_count(1)
    page.context.clear_cookies()
    login(page, "OPS_LEAD")
    expect(row(page, a).get_by_test_id("delete-shipment")).to_have_count(1)
    expect(row(page, b).get_by_test_id("delete-shipment")).to_have_count(1)


def test_lead_deletes_from_the_board_and_other_rows_remain(page, login, live_url, make_world):
    w = make_world()
    sid, other = w.shipments(2)
    login(page, "OPS_LEAD")
    r = row(page, sid)
    r.get_by_test_id("delete-shipment").click()
    confirm = r.get_by_test_id("delete-confirm")
    expect(confirm).to_be_disabled()
    r.get_by_test_id("delete-reason").fill("Stale test order")
    r.get_by_test_id("delete-confirm-id").fill(other)
    expect(confirm).to_be_disabled()
    expect(r.get_by_test_id("delete-hint")).to_be_visible()
    r.get_by_test_id("delete-confirm-id").fill(sid.lower() + " ")  # case-insensitive, trimmed
    expect(confirm).to_be_enabled()
    expect(r.get_by_test_id("delete-hint")).to_be_hidden()
    r.get_by_test_id("delete-confirm-id").fill(sid)
    expect(confirm).to_be_enabled()
    with page.expect_response(lambda x: x.url.endswith("/delete")) as resp:
        confirm.click()
    assert resp.value.status == 200
    expect(row(page, sid)).to_have_count(0)
    expect(row(page, other)).to_have_count(1)
    expect(page.get_by_test_id("flash").first).to_contain_text(f"Shipment {sid} deleted")
    assert page.url.endswith("board.html") or "/board" in page.url
    assert count(w, sid) == 0 and count(w, other) == 1


def test_at_facility_row_shows_the_warning_and_ops_deletes_it(page, login, live_url, make_world):
    w = make_world()
    sid, other = w.shipments(2)
    with w.engine.begin() as c:
        c.execute(text("UPDATE shipments SET current_status = 'IN_DOCK' WHERE shipment_id = :s"), {"s": sid})
    login(page, "OPS")
    r = row(page, sid)
    r.get_by_test_id("delete-shipment").click()
    expect(r.get_by_test_id("delete-at-facility-warning")).to_have_text(
        "The truck is currently at the facility. Deleting removes its gate and dock record too.")
    row(page, other).get_by_test_id("delete-shipment").click()
    expect(row(page, other).get_by_test_id("delete-at-facility-warning")).to_be_hidden()
    r.get_by_test_id("delete-reason").fill("Wrong order")
    r.get_by_test_id("delete-confirm-id").fill(sid)
    with page.expect_response(lambda x: x.url.endswith("/delete")) as resp:
        r.get_by_test_id("delete-confirm").click()
    assert resp.value.status == 200
    assert count(w, sid) == 0 and count(w, other) == 1


def test_open_delete_form_survives_a_poll_cycle(page, login, live_url, make_world):
    w = make_world()
    sid = w.shipments(1)[0]
    page.clock.install()
    login(page, "OPS_LEAD")
    r = row(page, sid)
    r.get_by_test_id("delete-shipment").click()
    r.get_by_test_id("delete-reason").fill("typing")
    page.get_by_role("heading", level=1).click()  # focus leaves the input; only the keep marker protects the form
    page.clock.run_for(60_000)
    expect(row(page, sid).get_by_test_id("delete-form")).to_be_visible()
    expect(row(page, sid).get_by_test_id("delete-reason")).to_have_value("typing")
