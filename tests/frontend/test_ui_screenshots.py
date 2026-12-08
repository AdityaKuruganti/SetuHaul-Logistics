"""UI review harness: screenshots of every screen in both themes and two viewports.

Skipped unless UI_SHOTS names an output directory:  UI_SHOTS=<dir> pytest -m browser tests/frontend/test_ui_screenshots.py
Files are named <screen>-<theme>-<width>.png (theme dark|light, width 1440|390). Animations are switched off
(reduced motion) so the pictures are stable. This test asserts only that every page loaded; it is a review aid.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from setuhaul import capacity as cap
from setuhaul.capacity import DRIVER, Actor
from setuhaul.escalations import raise_escalation
from tests.capacity_fixtures import OPS_ACTOR, ist, key
from tests.frontend.test_lead_traces_costs import seeded  # noqa: F401  (fixture: trace spans and usage rows)

pytestmark = [pytest.mark.browser,
              pytest.mark.skipif(not os.environ.get("UI_SHOTS"), reason="set UI_SHOTS=<output dir> to take UI screenshots")]

SIZES = {"1440": {"width": 1440, "height": 900}, "390": {"width": 390, "height": 844}}
THEMES = ("dark", "light")


def _hold_request(world, stack, sid, hour):
    driver = world.one("SELECT driver_id FROM shipments WHERE shipment_id = :s", s=sid)["driver_id"]
    actor = Actor(DRIVER, driver)
    held = cap.hold_window(world.engine, stack.clock, stack.settings, actor=actor, idempotency_key=key("h"), shipment_id=sid,
                           **world.window_kwargs(hour))
    assert held.outcome == "HELD", held
    req = cap.request_booking(world.engine, stack.clock, stack.settings, actor=actor, idempotency_key=key("r"), claim_id=held.claim_id)
    assert req.outcome == "REQUESTED", req


def _book(world, stack, sid, hour, dock=0):
    res = cap.book_initial(world.engine, stack.clock, stack.settings, actor=OPS_ACTOR, idempotency_key=key("b"),
                           shipment_id=sid, start_slot_id=world.slot(dock, hour))
    assert res.outcome == "CONFIRMED", res


def test_take_ui_screenshots(browser, live_url, ops_user, make_world, stack, seeded, issue_tracking, issue_handover):  # noqa: F811
    out = Path(os.environ["UI_SHOTS"])
    out.mkdir(parents=True, exist_ok=True)
    w = make_world(docks=3)
    s1, s2, s3 = w.shipments(3)
    _book(w, stack, s1, 9)
    _book(w, stack, s2, 10, dock=1)
    _hold_request(w, stack, s3, 13)
    stack.clock.set(ist(9, 0))
    with w.engine.begin() as c:
        raise_escalation(c, stack.clock, trigger_code="E4", trigger_detail="NO_WINDOW", shipment_id=s3,
                         dedupe_key=f"SHOT:{s3}", handoff={"summary_code": "NO_FEASIBLE_WINDOW", "facts": {"note": "x"}, "options_tried": []})
    issue_handover(s1)
    tracking = issue_tracking(s1)
    username, password = ops_user("OPS_LEAD")
    fac = w.facility_id
    sid = seeded["sid"]

    console = [
        ("board", f"/app/ops/board.html?facility_id={fac}"),
        ("approvals", f"/app/ops/approvals.html?facility_id={fac}"),
        ("timeline", f"/app/ops/timeline.html?facility_id={fac}&day=2026-08-10"),
        ("gate", f"/app/ops/gate.html?facility_id={fac}"),
        ("escalations", "/app/ops/escalations.html"),
        ("shipment", f"/app/ops/shipment.html?id={s1}"),
        ("traces", "/app/traces/"),
        ("request", f"/app/traces/request.html?id={seeded['http']}"),
        ("chat-run", f"/app/traces/chat.html?id={seeded['chat']}"),
        ("costs", "/app/traces/costs.html"),
        ("order", f"/app/traces/order.html?id={sid}"),
        ("order-cost", f"/app/traces/order-cost.html?id={sid}"),
        ("prices", "/app/traces/prices.html"),
    ]
    taken: list[str] = []
    for theme in THEMES:
        for size_name, viewport in SIZES.items():
            suffix = f"{theme}-{size_name}"

            def shoot(page, name, _suffix=suffix):
                page.wait_for_timeout(350)
                path = out / f"{name}-{_suffix}.png"
                page.screenshot(path=str(path), full_page=True)
                taken.append(path.name)

            def new_context():
                ctx = browser.new_context(viewport=viewport, reduced_motion="reduce")
                ctx.add_init_script(f"try{{localStorage.setItem('sh-theme','{theme}')}}catch(e){{}}")
                return ctx

            # public pages: landing, login, track
            ctx = new_context()
            page = ctx.new_page()
            page.goto(f"{live_url}/app/")
            page.get_by_test_id("link-ops").wait_for()
            shoot(page, "landing")
            page.goto(f"{live_url}/app/login")
            page.get_by_test_id("login-submit").wait_for()
            shoot(page, "login")
            page.goto(f"{live_url}/app/track/")
            page.get_by_test_id("track-id").wait_for()
            shoot(page, "track")
            page.get_by_test_id("track-id").fill(tracking)
            page.get_by_test_id("track-submit").click()
            page.get_by_test_id("journey-status").wait_for()
            shoot(page, "track-journey")
            ctx.close()

            # signed-in console screens
            ctx = new_context()
            page = ctx.new_page()
            page.goto(f"{live_url}/app/login")
            page.get_by_test_id("login-username").fill(username)
            page.get_by_test_id("login-password").fill(password)
            page.get_by_test_id("login-submit").click()
            page.wait_for_url(re.compile(r"/app/ops/board"))
            for name, path in console:
                page.goto(live_url + path)
                page.wait_for_load_state("networkidle")
                shoot(page, name)
            ctx.close()
    assert len(taken) == len(THEMES) * len(SIZES) * (4 + len(console))
