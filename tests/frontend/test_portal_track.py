"""B16 WP3: customer tracking page (R1, R2, R3, R6) and the api.js header contract.
Replaces the HTML-route tests of tests/test_portal_b13.py. Skips cleanly without Playwright/Chromium (conftest)."""
from __future__ import annotations

import re

import pytest
from sqlalchemy import text

from tests.test_capacity_bookings import Ctx

pytestmark = pytest.mark.browser

XSS = "<img src=x onerror=window.__xss=1>"
CANARIES = ("CANARYDRIVERNAME", "CANARYPHONE", "CANARYTRUCK77", "CANARYESC", "CANARYAUDIT", "CANARYNOTE", "CANARYSTAFF",
            "CANARYCUSTOMER")


@pytest.fixture
def ctx(world, db, clock, stack):
    return Ctx(world, db, clock, stack.settings)


def track(page, live_url, tracking_id):
    page.goto(f"{live_url}/app/track/")
    page.get_by_test_id("track-id").fill(tracking_id)
    page.get_by_test_id("track-submit").click()


def test_journey_shows_only_allow_listed_fields_and_never_canaries(page, live_url, ctx, plant_canaries, issue_tracking,
                                                                  api_calls):
    (sid,) = ctx.w.shipments()
    ctx.booked(sid, hour=10)
    plant_canaries(sid)
    calls = api_calls(page)
    bodies: list[str] = []
    page.on("response", lambda r: bodies.append(r.text()) if r.url.endswith("/api/v1/portal/track") and r.ok else None)
    track(page, live_url, issue_tracking(sid))
    page.get_by_test_id("journey-status").wait_for()
    assert "10:00-11:00" in page.get_by_test_id("journey-status").inner_text()
    dom = page.content() + page.inner_text("body")
    for canary in CANARIES:
        assert canary.lower() not in dom.lower(), canary
        assert all(canary.lower() not in b.lower() for b in bodies), canary
    for word in ("driver", "truck", "priority", "escalation", "chat"):
        assert word not in page.inner_text("main").lower(), word
    assert any(c["path"] == "/api/v1/portal/track" and c["method"] == "POST" for c in calls)


def test_tracking_id_is_never_in_url_or_storage(page, live_url, ctx, issue_tracking):
    (sid,) = ctx.w.shipments()
    ctx.booked(sid, hour=10)
    code = issue_tracking(sid)
    track(page, live_url, code)
    page.get_by_test_id("journey-status").wait_for()
    assert code not in page.url
    store = page.evaluate("JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage), document.cookie])")
    assert code not in store
    assert page.evaluate("history.length") <= 2


def test_wrong_unknown_and_malformed_ids_get_one_identical_message(page, live_url, issue_tracking, ctx):
    (sid,) = ctx.w.shipments()
    ctx.booked(sid, hour=10)
    real = issue_tracking(sid)
    messages = set()
    for bad in ("TRK-AAAA-BBBB", real[:-1] + ("A" if real[-1] != "A" else "B"), "!!not an id!!", XSS):
        track(page, live_url, bad)
        page.get_by_test_id("track-error").wait_for(state="visible")
        messages.add(page.get_by_test_id("track-error").inner_text())
    assert len(messages) == 1, messages
    assert page.evaluate("window.__xss") is None


def test_held_only_booking_shows_no_window(page, live_url, ctx, issue_tracking):
    """R2: a HELD (not confirmed) booking is never shown to the customer."""
    (sid,) = ctx.w.shipments()
    assert ctx.hold(sid, hour=11).outcome == "HELD"
    track(page, live_url, issue_tracking(sid))
    page.get_by_test_id("journey-status").wait_for()
    text_ = page.get_by_test_id("journey-status").inner_text()
    assert "11:00-12:00" not in text_ and "Delivery window:" not in text_


def test_hostile_text_in_the_response_renders_as_text(page, live_url, ctx, issue_tracking, db):
    (sid,) = ctx.w.shipments()
    ctx.booked(sid, hour=10)
    with db.begin() as c:
        c.execute(text("UPDATE shipments SET order_reference = :r WHERE shipment_id = :s"), {"r": XSS, "s": sid})
    track(page, live_url, issue_tracking(sid))
    page.get_by_test_id("journey-status").wait_for()
    assert XSS in page.get_by_test_id("journey-status").inner_text()
    assert page.locator("img[src='x']").count() == 0
    assert page.evaluate("window.__xss") is None


def test_api_js_sends_csrf_and_traceparent(page, live_url, api_calls):
    """api.js: unsafe calls carry X-CSRF-Token (from the readable cookie), a W3C traceparent and JSON."""
    calls = api_calls(page)
    page.goto(f"{live_url}/app/track/")
    page.context.add_cookies([{"name": "setuhaul_csrf", "value": "csrf-test-token", "url": live_url}])
    result = page.evaluate("""async () => {
        const { apiPost, apiGet, ApiError } = await import('/app/shared/api.js');
        let err = null;
        try { await apiPost('/api/v1/portal/track', { tracking_id: 'TRK-NOPE-NOPE' }, { idempotencyKey: 'k-1' }); }
        catch (e) { err = { name: e.name, status: e.status, code: e.code, isApiError: e instanceof ApiError }; }
        await apiGet('/api/v1/config');
        return err;
    }""")
    assert result["isApiError"] and result["status"] == 404 and result["code"]
    post = next(c for c in calls if c["method"] == "POST" and c["path"] == "/api/v1/portal/track" and c["headers"].get("idempotency-key") == "k-1")
    assert post["headers"]["x-csrf-token"] == "csrf-test-token"
    assert re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-01", post["headers"]["traceparent"])
    assert post["headers"]["content-type"].startswith("application/json")
    get = next(c for c in calls if c["method"] == "GET" and c["path"] == "/api/v1/config")
    assert re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-01", get["headers"]["traceparent"])
    assert "x-csrf-token" not in get["headers"]


def test_journey_header_shows_tracking_id_and_order(page, live_url, ctx, issue_tracking):
    (sid,) = ctx.w.shipments()
    ctx.booked(sid, hour=10)
    code = issue_tracking(sid)
    track(page, live_url, f"  {code.lower()} ")
    ids = page.get_by_test_id("journey-ids")
    ids.wait_for()
    txt = ids.inner_text()
    assert f"Tracking ID: {code} · Order " in txt
