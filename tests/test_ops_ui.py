"""B7b UI smoke tests (FastAPI TestClient): sign-in flow, every screen per role, primary actions returning their
partials, the single right button per Gate card state, driver vs staff times, CSRF rejection, autoescape, request id
in the footer, local times, poll interval, nav slots."""
from __future__ import annotations

import html
import re
from datetime import timedelta

import pytest
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.api import create_app
from setuhaul.capacity import DRIVER, Actor
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.escalations import raise_escalation
from tests.ops_fixtures import *  # noqa: F401,F403
from tests.ops_fixtures import NOW, PASSWORD, Api, ist, key

OPS_ACTOR = Actor("OPS", "ops-fixture")
HOSTILE = '<script>alert("x")</script>'


# ------------------------------------------------------------------------------------------------ helpers

class Web:
    """A signed-in browser: HTML login, CSRF token read from the page like a form would."""

    def __init__(self, api: Api):
        self.api = api
        self.c = api.client
        self.c.follow_redirects = False
        self.csrf = ""

    def login(self, password: str = PASSWORD):
        r = self.c.post("/login", data={"username": self.api.username, "password": password})
        if r.status_code == 303:
            self.csrf = csrf_of(self.c.get(r.headers["location"]).text)
        return r

    def get(self, path, **params):
        return self.c.get(path, params=params or None)

    def post(self, path, data=None, *, token=True, header=False):
        data = {"idem": key("ui"), **(data or {})}
        headers = {}
        if token and not header:
            data["csrf_token"] = self.csrf
        if token and header:
            headers["X-CSRF-Token"] = self.csrf
        return self.c.post(path, data=data, headers=headers)


def csrf_of(page: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', page) or re.search(r'"X-CSRF-Token": "([^"]+)"', page)
    return html.unescape(m.group(1)) if m else ""


@pytest.fixture
def web_for(app, ops_engine):
    stamp = int(NOW.timestamp()) % 100000
    n = iter(range(1, 1000))

    def factory(role="OPS", facility_id=None, login=True, application=None) -> Web:
        api = Api(application or app, ops_engine, f"ui-{role.lower()}-{stamp}-{next(n)}-{key()}", role, facility_id)
        web = Web(api)
        if login:
            assert web.login().status_code == 303
        return web

    return factory


def requested(world, clock, settings, sid, hour=9):
    driver = world.one("SELECT driver_id FROM shipments WHERE shipment_id = :s", s=sid)["driver_id"]
    a = Actor(DRIVER, driver)
    h = cap.hold_window(world.engine, clock, settings, actor=a, idempotency_key=key("h"), shipment_id=sid,
                        **world.window_kwargs(hour))
    assert h.outcome == "HELD", h
    r = cap.request_booking(world.engine, clock, settings, actor=a, idempotency_key=key("r"), claim_id=h.claim_id)
    assert r.outcome == "REQUESTED", r
    return r.claim_id


def booked(world, clock, settings, sid, hour=9, dock=0):
    r = cap.book_initial(world.engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key("b"), shipment_id=sid,
                         start_slot_id=world.slot(dock, hour))
    assert r.outcome == "CONFIRMED", r
    return r.claim_id


def card_html(page: str, sid: str) -> str:
    m = re.search(rf'<article[^>]*data-shipment="{re.escape(sid)}".*?</article>', page, re.S)
    assert m, f"no card for {sid}"
    return m.group(0)


def step_buttons(card: str) -> list[str]:
    return re.findall(r'name="step" value="([A-Z_]+)"', card)


# ------------------------------------------------------------------------------------------------ sign-in

def test_sign_in_flow(web_for, app):
    w = web_for(login=False)
    r = w.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = w.get("/board")
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/board"
    page = w.get("/login")
    assert page.status_code == 200 and "Sign in" in page.text and 'name="password" type="password"' in page.text
    bad = w.c.post("/login", data={"username": w.api.username, "password": "nope-nope-nope"})
    assert bad.status_code == 401 and "Wrong username or password" in bad.text and "password" not in bad.text.split("</form>")[1]
    r = w.c.post("/login", data={"username": w.api.username, "password": PASSWORD, "next": "/approvals"})
    assert r.status_code == 303 and r.headers["location"] == "/approvals"
    w.csrf = csrf_of(w.get("/approvals").text)
    assert w.get("/").headers["location"] == "/board"
    out = w.post("/logout")
    assert out.status_code == 303 and out.headers["location"] == "/login"
    assert w.get("/board").status_code == 303


def test_login_next_cannot_leave_the_site(web_for):
    w = web_for(login=False)
    for evil in ("//evil.example/x", "https://evil.example", "/\\evil"):
        r = w.c.post("/login", data={"username": w.api.username, "password": PASSWORD, "next": evil})
        assert r.status_code == 303 and r.headers["location"] == "/board", evil
        w.c.cookies.clear()


def test_staff_lands_on_gate(web_for, world):
    w = web_for("STAFF", world.facility_id, login=False)
    r = w.c.post("/login", data={"username": w.api.username, "password": PASSWORD})
    assert r.headers["location"] == "/gate"


def test_deactivated_user_is_signed_out(web_for, ops_engine):
    w = web_for()
    with ops_engine.begin() as c:
        c.execute(text("UPDATE ops_users SET active_flag = false WHERE user_id = :u"), {"u": w.api.user.user_id})
    assert w.get("/board").status_code == 303


# ------------------------------------------------------------------------------------------------ screens per role

SCREENS = {"/board": "Orders and pickups", "/approvals": "Approval and booking queue", "/timeline": "Dock timeline",
           "/gate": "Gate and docks", "/escalations": "Escalation queue"}


@pytest.mark.parametrize("path", SCREENS)
def test_every_screen_renders_for_ops(web_for, world, path):
    world.shipments(1)
    w = web_for("OPS")
    r = w.get(path, facility_id=world.facility_id) if path in ("/timeline", "/gate") else w.get(path)
    assert r.status_code == 200 and SCREENS[path] in r.text
    assert 'id="request-id"' in r.text and "unpkg.com/htmx.org@1.9.12" in r.text


@pytest.mark.parametrize("path", ["/board", "/gate"])
def test_staff_screens(web_for, world, path):
    world.shipments(1)
    w = web_for("STAFF", world.facility_id)
    r = w.get(path)
    assert r.status_code == 200 and SCREENS[path] in r.text
    assert "Mark pickup" not in r.text  # the board is read-only for staff


@pytest.mark.parametrize("path", ["/approvals", "/timeline", "/escalations"])
def test_staff_is_refused_ops_screens(web_for, world, path):
    w = web_for("STAFF", world.facility_id)
    r = w.get(path)
    assert r.status_code == 403 and "Not allowed" in r.text and "Request id:" in r.text
    assert w.get("/approvals/panel").status_code == 403


@pytest.mark.parametrize("path", list(SCREENS) + ["/board/rows", "/gate/board", "/approvals/panel"])
def test_anonymous_is_redirected_to_sign_in(app, path):
    from fastapi.testclient import TestClient
    r = TestClient(app, follow_redirects=False).get(path)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_staff_cannot_open_another_facility(web_for, world, make_world):
    other = make_world()
    w = web_for("STAFF", world.facility_id)
    assert w.get("/gate", facility_id=other.facility_id).status_code == 403
    assert w.get("/board", facility_id=other.facility_id).status_code == 403
    assert w.get("/gate/find", q="REG", facility_id=other.facility_id).status_code == 403


def test_nav_slots_for_traces_and_cost(web_for, world):
    ops, lead, staff = web_for("OPS"), web_for("OPS_LEAD"), web_for("STAFF", world.facility_id)
    assert 'data-slot="traces"' in ops.get("/board").text and 'data-slot="cost"' not in ops.get("/board").text
    page = lead.get("/board").text
    assert 'data-slot="traces"' in page and 'data-slot="cost"' in page
    page = staff.get("/board").text
    assert 'data-slot="traces"' not in page and 'data-slot="cost"' not in page and "Approvals" not in page


def test_poll_interval_comes_from_settings(ops_engine, clock, web_for, world):
    app7 = create_app(engine=ops_engine, clock=clock, settings=Settings(password_scrypt_n=2**10, console_poll_seconds=7))
    w = web_for("OPS", application=app7)
    assert "every 7s" in w.get("/gate", facility_id=world.facility_id).text
    assert "every 7s" in w.get("/board").text


# ------------------------------------------------------------------------------------------------ request id

def test_request_id_in_footer_matches_header_and_error_pages(web_for, app):
    w = web_for("OPS")
    r = w.c.get("/board", headers={"X-Request-ID": "trace-me-0001"})
    assert r.headers["X-Request-ID"] == "trace-me-0001" and "<code id=\"request-id\">trace-me-0001</code>" in r.text
    r = w.c.get("/no/such/page", headers={"X-Request-ID": "lost-page-0002"})
    assert r.status_code == 404 and "lost-page-0002" in r.text and r.headers["X-Request-ID"] == "lost-page-0002"
    r = w.c.get("/login")
    assert re.search(r'<code id="request-id">([0-9a-f]{32})</code>', r.text).group(1) == r.headers["X-Request-ID"]


def test_failed_action_flash_shows_request_id(web_for, world, clock, settings):
    (sid,) = world.shipments(1)
    booked(world, clock, settings, sid)
    w = web_for("OPS")
    page = w.get("/gate", facility_id=world.facility_id)
    r = w.post("/gate/step", {"shipment_id": sid, "step": "DOCK_IN", "facility_id": world.facility_id})
    assert r.status_code == 200 and "not the next step" in r.text
    rid = r.headers["X-Request-ID"]
    assert f"<code>{rid}</code>" in r.text


def test_api_errors_keep_their_json_shape(app):
    from fastapi.testclient import TestClient
    r = TestClient(app).get("/api/ops/board")
    assert r.status_code == 401 and r.json() == {"detail": {"outcome": "UNAUTHENTICATED"}}


# ------------------------------------------------------------------------------------------------ CSRF

@pytest.mark.parametrize("path,data", [
    ("/gate/step", {"shipment_id": "x", "step": "GATE_IN"}),
    ("/gate/undo", {"shipment_id": "x"}),
    ("/gate/unexpected", {}),
    ("/approvals/book", {"shipment_id": "x", "start_slot_id": "y"}),
    ("/approvals/abc/confirm", {}), ("/approvals/abc/reject", {"reason": "x"}), ("/approvals/abc/assign", {}),
    ("/timeline/move", {"priority_shipment_id": "x", "moved_claim_id": "y"}),
    ("/escalations/abc/take", {}), ("/escalations/abc/resolve", {"resolution_code": "X"}),
    ("/board/pickup", {"shipment_id": "x", "departure_local": "2026-08-10T05:00"}), ("/logout", {}),
])
def test_forms_without_a_valid_csrf_token_are_refused(web_for, path, data):
    w = web_for("OPS")
    for kwargs in ({"token": False}, {"token": True}):
        if kwargs["token"]:
            w.csrf = "forged-token"
        r = w.post(path, data, **kwargs)
        assert r.status_code == 403 and "CSRF check failed" in r.text and "Request id:" in r.text, (path, kwargs)


def test_csrf_token_in_header_or_field_is_accepted(web_for, world):
    w = web_for("OPS")
    assert w.post("/escalations/nope/take", header=True).status_code == 200  # HTMX style: header only
    assert w.post("/escalations/nope/take").status_code == 200  # plain form: hidden field only


# ------------------------------------------------------------------------------------------------ board

def test_board_shows_alerts_local_times_and_pickup_form(web_for, world, clock, settings):
    ok, unbooked, bad = world.shipments(3)
    world.invalidate(bad)
    booked(world, clock, settings, ok, hour=9)
    with world.engine.begin() as c:
        c.execute(text("UPDATE shipments SET current_status = 'ASSIGNED', actual_departure_ts = NULL WHERE shipment_id = :s"),
                  {"s": unbooked})
        c.execute(text("""INSERT INTO ops_alerts (alert_type, shipment_id, facility_id, raised_at, dedupe_key)
                          VALUES ('BOOKING_UNFIT', :s, :f, :t, :k)"""),
                  {"s": ok, "f": world.facility_id, "t": NOW, "k": key("u")})
    w = web_for("OPS")
    page = w.get("/board", facility_id=world.facility_id).text
    row = re.search(rf'<tr data-shipment="{ok}">.*?</tr>', page, re.S).group(0)
    assert "booking unfit" in row and "09:00" in row and "03:30" not in row  # facility-local, not UTC
    assert "valid not booked" in re.search(rf'<tr data-shipment="{unbooked}">.*?</tr>', page, re.S).group(0)
    assert "Mark pickup" in page and "DRIVER_MISSING_OR_INACTIVE" in page
    only = w.get("/board/rows", facility_id=world.facility_id, alert="BOOKING_UNFIT").text
    assert ok in only and unbooked not in only


def test_board_manual_pickup_mark(web_for, world):
    (sid,) = world.shipments(1)
    with world.engine.begin() as c:
        c.execute(text("UPDATE shipments SET current_status = 'ASSIGNED', actual_departure_ts = NULL WHERE shipment_id = :s"),
                  {"s": sid})
    w = web_for("OPS")
    r = w.post("/board/pickup", {"shipment_id": sid, "departure_local": "2026-08-10T05:00", "facility_id": world.facility_id})
    assert r.status_code == 200 and "Done." in r.text and "OPS_MANUAL" in r.text
    row = world.one("SELECT departure_ts FROM pickup_events WHERE shipment_id = :s", s=sid)
    assert row["departure_ts"] == ist(5, 0)  # the browser time was read as facility-local
    r = w.post("/board/pickup", {"shipment_id": sid, "departure_local": ""})
    assert "Please check the form" in r.text
    assert web_for("STAFF", world.facility_id).post("/board/pickup", {"shipment_id": sid}).status_code == 403


# ------------------------------------------------------------------------------------------------ approvals

def test_approval_actions_return_the_refreshed_panel(web_for, make_world, clock, settings):
    w_ = make_world(docks=2)
    a, b, c_, d = w_.shipments(4)
    ca, cb = requested(w_, clock, settings, a, 9), requested(w_, clock, settings, b, 10)
    web = web_for("OPS")
    page = web.get("/approvals", facility_id=w_.facility_id).text
    assert ca in page and cb in page and f'data-shipment="{c_}"' in page and f'data-shipment="{d}"' in page
    assert "Book the first slot" in page and 'name="start_slot_id"' in page
    f = {"facility_id": w_.facility_id}
    r = web.post(f"/approvals/{ca}/confirm", f)
    assert r.status_code == 200 and "Booking confirmed." in r.text and ca not in r.text.split("Valid orders")[0].split("data-claim=")[0] + ""
    assert w_.claim(ca)["status"] == "CONFIRMED"
    r = web.post(f"/approvals/{cb}/reject", {**f, "reason": ""})
    assert "Please check the form" in r.text or "reason" in r.text.lower()
    r = web.post(f"/approvals/{cb}/reject", {**f, "reason": "No capacity"})
    assert "Request rejected." in r.text and w_.claim(cb)["status"] == "REJECTED"
    start = re.search(r'name="start_slot_id" value="([^"]+)"', r.text).group(1)
    sid = re.search(r'name="shipment_id" value="([^"]+)"', r.text).group(1)
    r = web.post("/approvals/book", {**f, "shipment_id": sid, "start_slot_id": start})
    assert "Booking confirmed." in r.text and w_.count("capacity_claims", "shipment_id = :s AND status = 'CONFIRMED'", s=sid) >= 1
    r = web.post("/approvals/book", {**f, "shipment_id": sid, "start_slot_id": start})
    assert "already has a booking" in r.text  # a second booking is refused with a typed message
    cc = requested(w_, clock, settings, c_ if c_ != sid else d, 12)
    other_dock = w_.slot(1, 12)
    r = web.post(f"/approvals/{cc}/assign", {**f, "target_start_slot_id": other_dock, "reason": "closer"})
    assert "Booking confirmed." in r.text and w_.claim(cc)["slot_id"] == other_dock


def test_approval_overdue_flag(web_for, world, clock, settings):
    (sid,) = world.shipments(1)
    requested(world, clock, settings, sid)
    clock.advance(minutes=settings.request_overdue_min + 1)
    page = web_for("OPS").get("/approvals", facility_id=world.facility_id).text
    assert "overdue" in page and 'class="card flag"' in page


# ------------------------------------------------------------------------------------------------ timeline

def test_timeline_bars_states_unfit_and_proposals_with_move(web_for, make_world, clock, settings):
    w_ = make_world(docks=1, hours=range(8, 14), slot_minutes=30)
    (n,) = w_.shipments(1, unload_min=70)
    (p,) = w_.shipments(1, unload_min=100)  # needs four 30-minute slots
    with w_.engine.begin() as c:
        c.execute(text("UPDATE shipments SET priority_code = 'CRITICAL' WHERE shipment_id = :s"), {"s": p})
        # leave only N's run (09:00-10:30), the slot after it, and a three-slot alternative: P has no free window
        for h, mm in ((8, 0), (8, 30), (11, 0), (11, 30), (13, 30)):
            c.execute(text("UPDATE appointment_slots SET slot_status = 'BLOCKED', block_reason = 'TEST' WHERE slot_id = :s"),
                      {"s": w_.slot(0, h, mm)})
    claim_n = booked(w_, clock, settings, n, hour=9)  # a run of three 30-minute slots
    with w_.engine.begin() as c:
        c.execute(text("""INSERT INTO ops_alerts (alert_type, shipment_id, facility_id, dock_id, raised_at, dedupe_key)
                          VALUES ('BOOKING_UNFIT', :s, :f, :d, :t, :k)"""),
                  {"s": n, "f": w_.facility_id, "d": w_.dock_ids[0], "t": NOW, "k": key("u")})
    web = web_for("OPS")
    page = web.get("/timeline", facility_id=w_.facility_id, day="2026-08-10").text
    bar = re.search(rf'<div class="bar [^"]*" data-booking="{claim_n}"[^>]*>.*?</div>', page, re.S).group(0)
    assert "confirmed" in bar and "unfit" in bar and "⚠" in bar and n in bar
    left, width = map(float, re.search(r"left:([\d.]+)%;width:([\d.]+)%", bar).groups())
    assert 0 <= left < 100 and 0 < width <= 100 - left
    assert page.count('class="slot blocked"') >= 1 and 'class="slot free"' in page
    assert "BOOKING_UNFIT" in page and "Priority proposals" in page
    # the proposal offers a Move form; the moved booking starts in < 60 min only when clock is close
    assert 'hx-post="/timeline/move"' in page and f'name="moved_claim_id" value="{claim_n}"' in page
    clock.set(ist(8, 30))  # under the 60-minute notice: a written reason is required
    page = web.get("/timeline/panel", facility_id=w_.facility_id, day="2026-08-10").text
    assert 'placeholder="Written reason (required)" required' in page
    form_alt = re.search(r'name="alternative_slot_id" value="([^"]+)"', page).group(1)
    r = web.post("/timeline/move", {"facility_id": w_.facility_id, "day": "2026-08-10", "priority_shipment_id": p,
                                    "moved_claim_id": claim_n, "alternative_slot_id": form_alt, "reason": ""})
    assert "written reason" in r.text.lower() or "REASON_REQUIRED" in r.text
    r = web.post("/timeline/move", {"facility_id": w_.facility_id, "day": "2026-08-10", "priority_shipment_id": p,
                                    "moved_claim_id": claim_n, "alternative_slot_id": form_alt, "reason": "Medical load"})
    assert "Priority reschedule done." in r.text
    assert w_.count("capacity_claims", "shipment_id = :s AND status = 'CONFIRMED' AND run_index = 0", s=p) == 1


# ------------------------------------------------------------------------------------------------ gate and docks

def test_gate_card_shows_exactly_the_next_valid_button_per_state(web_for, make_world, clock, settings):
    w_ = make_world(docks=2)
    (sid,) = w_.shipments(1)
    booked(w_, clock, settings, sid, hour=9)
    clock.set(ist(9, 0))
    web = web_for("STAFF", w_.facility_id)
    expected = [("GATE_IN", "Gate in"), ("SEND_TO_DOCK", "Send to dock D1"), ("DOCK_IN", "Dock in"),
                ("UNLOAD_START", "Start unload"), ("UNLOAD_END", "Unload done"), ("GATE_OUT", "Gate out")]
    columns = ["col-expected", "col-in_yard", "col-in_yard", "col-at_dock", "col-at_dock", "col-leaving"]
    for (step, label), col in zip(expected, columns):
        page = web.get("/gate/board").text
        card = card_html(page, sid)
        assert step_buttons(card) == [step], (step, step_buttons(card))
        assert label in card and card.count('class="big"') == 1
        section = re.search(rf'<section[^>]*id="{col}".*?</section>', page, re.S).group(0)
        assert sid in section
        r = web.post("/gate/step", {"shipment_id": sid, "step": step, "facility_id": w_.facility_id})
        assert r.status_code == 200 and "Step recorded." in r.text, r.text[:400]
        clock.advance(seconds=30)
    page = web.get("/gate/board").text
    assert f'data-shipment="{sid}"' not in page and "Closed today: <b>1</b>" in page  # visit closed


def test_gate_is_one_step_at_a_time_and_server_time_only(web_for, make_world, clock, settings):
    w_ = make_world(docks=1)
    (sid,) = w_.shipments(1)
    booked(w_, clock, settings, sid, hour=9)
    clock.set(ist(9, 0))
    web = web_for("STAFF", w_.facility_id)
    page = web.get("/gate/board").text
    assert "datetime-local" not in card_html(page, sid)  # nothing is typed on a normal tap
    r = web.post("/gate/step", {"shipment_id": sid, "step": "UNLOAD_END", "facility_id": w_.facility_id})
    assert "not the next step" in r.text
    assert w_.count("facility_events", "shipment_id = :s", s=sid) == 0


def test_gate_card_detail_history_undo_late_entry_and_other_dock(web_for, make_world, clock, settings):
    w_ = make_world(docks=2)
    (sid,) = w_.shipments(1)
    booked(w_, clock, settings, sid, hour=9)
    clock.set(ist(9, 0))
    web = web_for("STAFF", w_.facility_id)
    assert web.post("/gate/step", {"shipment_id": sid, "step": "GATE_IN", "facility_id": w_.facility_id}).status_code == 200
    detail = web.get(f"/gate/card/{sid}", facility_id=w_.facility_id).text
    assert "History" in detail and "Gate in" in detail and "FACILITY_STAFF" in detail
    assert "Undo last step (Gate in)" in detail and "Happened earlier?" in detail and "Different dock" in detail
    # late entry needs a reason; the form field is required, the service also refuses an empty one
    r = web.post("/gate/step", {"shipment_id": sid, "step": "SEND_TO_DOCK", "facility_id": w_.facility_id,
                                "event_local": "2026-08-10T08:00", "late_reason": "tablet offline"})
    assert "before the previous step" in r.text or "must be after" in r.text
    clock.advance(minutes=5)
    r = web.post("/gate/step", {"shipment_id": sid, "step": "SEND_TO_DOCK", "facility_id": w_.facility_id,
                                "event_local": "2026-08-10T09:02"})
    assert "needs a reason" in r.text
    r = web.post("/gate/step", {"shipment_id": sid, "step": "SEND_TO_DOCK", "facility_id": w_.facility_id,
                                "event_local": "2026-08-10T09:02", "late_reason": "tablet offline"})
    assert "Step recorded." in r.text and 'id="detail"' in r.text  # the detail panel is cleared out-of-band
    ev = w_.one("SELECT is_late_entry, event_ts FROM facility_events WHERE shipment_id = :s AND event_type = 'SEND_TO_DOCK'", s=sid)
    assert ev["is_late_entry"] and ev["event_ts"] == ist(9, 2)
    # different dock needs a reason
    r = web.post("/gate/step", {"shipment_id": sid, "step": "DOCK_IN", "facility_id": w_.facility_id,
                                "dock_id": w_.dock_ids[1]})
    assert "needs a reason" in r.text
    r = web.post("/gate/step", {"shipment_id": sid, "step": "DOCK_IN", "facility_id": w_.facility_id,
                                "dock_id": w_.dock_ids[1], "dock_reason": "D1 jammed"})
    assert "Step recorded." in r.text
    # undo inside the window, refused after it
    r = web.post("/gate/undo", {"shipment_id": sid, "facility_id": w_.facility_id})
    assert "Step undone." in r.text and w_.one("SELECT status FROM capacity_claims WHERE shipment_id = :s AND run_index = 0", s=sid)["status"] == "CONFIRMED"
    clock.advance(minutes=settings.undo_window_min + 1)
    assert "Undo last step" not in web.get(f"/gate/card/{sid}", facility_id=w_.facility_id).text
    r = web.post("/gate/undo", {"shipment_id": sid, "facility_id": w_.facility_id})
    assert "undo window has passed" in r.text


def test_gate_unexpected_truck_form_and_find(web_for, make_world, clock, settings):
    w_ = make_world(docks=1)
    (sid,) = w_.shipments(1)  # no booking
    clock.set(ist(9, 0))
    web = web_for("STAFF", w_.facility_id)
    r = web.post("/gate/unexpected", {"facility_id": w_.facility_id, "truck_registration": "RJ-14-0001", "carrier_name": "Acme"})
    assert "Unexpected truck recorded" in r.text and "unexpected truck at 09:00" in r.text and "RJ-14-0001" in r.text
    assert w_.count("escalations", "trigger_code = 'E11' AND handoff::text LIKE '%RJ-14-0001%'") == 1
    found = web.get("/gate/find", q="REG-W", facility_id=w_.facility_id).text
    assert sid in found and f"/gate/card/{sid}" in found
    assert "No truck matches" in web.get("/gate/find", q="zzzzz", facility_id=w_.facility_id).text
    detail = web.get(f"/gate/card/{sid}", facility_id=w_.facility_id).text
    assert "No booking here today" in detail
    r = web.post("/gate/step", {"shipment_id": sid, "step": "GATE_IN", "facility_id": w_.facility_id})
    assert "Unexpected truck recorded" in r.text and w_.count("capacity_claims", "shipment_id = :s", s=sid) == 0
    assert web.get("/gate/card/NOPE", facility_id=w_.facility_id).status_code == 404


def test_gate_shows_driver_and_staff_times_side_by_side_with_gap_flag(web_for, make_world, clock, settings):
    w_ = make_world(docks=1)
    (sid,) = w_.shipments(1)
    booked(w_, clock, settings, sid, hour=9)
    clock.set(ist(9, 0))
    web = web_for("STAFF", w_.facility_id)
    web.post("/gate/step", {"shipment_id": sid, "step": "GATE_IN", "facility_id": w_.facility_id})
    driver = w_.one("SELECT driver_id FROM shipments WHERE shipment_id = :s", s=sid)["driver_id"]
    with w_.engine.begin() as c:
        c.execute(text("""INSERT INTO driver_facility_reports (shipment_id, driver_id, facility_id, report_type, reported_ts,
                          received_at, reported_dock_code, idempotency_key) VALUES (:s, :d, :f, 'GATE_IN', :t, :t, 'D1', :k)"""),
                  {"s": sid, "d": driver, "f": w_.facility_id, "t": ist(9, 25), "k": key("rep")})
    clock.set(ist(9, 30))
    page = web.get("/gate/board").text
    card = card_html(page, sid)
    assert "Gate in: staff 09:00 · driver 09:25" in card and "gap 25.0 min" in card and "driver/staff gap" in card
    detail = web.get(f"/gate/card/{sid}", facility_id=w_.facility_id).text
    row = re.search(r"<tr><td>Gate in</td>.*?</tr>", detail, re.S).group(0)
    assert "09:00" in row and "09:25" in row and "25.0 min" in row and "flag" in row
    # the driver's report did not move anything: the next step is still send to dock
    assert step_buttons(card) == ["SEND_TO_DOCK"]


def test_gate_alert_banner_and_expected_column(web_for, make_world, clock, settings):
    w_ = make_world(docks=1)
    a, b = w_.shipments(2)
    booked(w_, clock, settings, a, hour=9)
    booked(w_, clock, settings, b, hour=17)  # beyond the 2 h horizon
    clock.set(ist(9, 20))
    with w_.engine.begin() as c:
        c.execute(text("""INSERT INTO ops_alerts (alert_type, shipment_id, facility_id, raised_at, dedupe_key)
                          VALUES ('NOT_AT_GATE', :s, :f, :t, :k)"""), {"s": a, "f": w_.facility_id, "t": NOW, "k": key("n")})
    page = web_for("OPS").get("/gate", facility_id=w_.facility_id).text
    assert 'id="alerts"' in page and "not at gate" in page and f'data-shipment="{a}"' in page and f'data-shipment="{b}"' not in page
    card = card_html(page, a)
    assert "arrive by 08:50" in card and "late" in card and "Gate in" in card
    assert "Expected · 1" in page and "In yard · 0" in page and "At dock · 0" in page and "Leaving · 0" in page


# ------------------------------------------------------------------------------------------------ escalations

def test_escalation_screen_take_and_resolve(web_for, world, clock):
    (sid,) = world.shipments(1)
    with world.engine.begin() as c:
        esc = raise_escalation(c, FakeClock(NOW), trigger_code="E4", trigger_detail="NO_WINDOW", shipment_id=sid,
                               dedupe_key=f"UI:{sid}", handoff={"summary_code": "NO_FEASIBLE_WINDOW",
                               "facts": {"options_seen": 0, "note": "cannot fit"}, "options_tried": []})
    clock.advance(minutes=20)
    web = web_for("OPS")
    page = web.get("/escalations", trigger="E4").text
    assert esc in page and "NO_FEASIBLE_WINDOW" in page and "cannot fit" in page and "open 0:20" in page
    r = web.post(f"/escalations/{esc}/take", {"trigger": "E4"})
    assert r.status_code == 200 and "Done." in r.text and f"user {web.api.user.user_id}" in r.text
    other = web_for("OPS")
    r = other.post(f"/escalations/{esc}/take")
    assert "Another person already took this item." in r.text
    r = web.post(f"/escalations/{esc}/resolve", {"resolution_code": "SENT_TO_PLANNING", "note": "called planner"})
    assert "Done." in r.text and esc not in r.text
    assert world.one("SELECT status, resolution FROM escalations WHERE escalation_id = :e", e=esc)["status"] == "RESOLVED"


# ------------------------------------------------------------------------------------------------ escaping

def test_hostile_strings_are_escaped_everywhere(web_for, make_world, clock, settings):
    w_ = make_world(docks=1)
    (sid,) = w_.shipments(1)
    booked(w_, clock, settings, sid, hour=9)
    (req,) = w_.shipments(1)
    claim = requested(w_, clock, settings, req, hour=11)
    with w_.engine.begin() as c:
        c.execute(text("UPDATE shipments SET customer_name = :h WHERE shipment_id = ANY(:s)"), {"h": HOSTILE, "s": [sid, req]})
        c.execute(text("UPDATE drivers SET driver_name = :h WHERE driver_id IN (SELECT driver_id FROM shipments WHERE shipment_id = :s)"),
                  {"h": HOSTILE, "s": sid})
        raise_escalation(c, FakeClock(NOW), trigger_code="E4", trigger_detail=HOSTILE, shipment_id=sid,
                         dedupe_key=f"HOST:{sid}", handoff={"summary_code": HOSTILE, "facts": {"k": HOSTILE},
                                                            "options_tried": []})
    clock.set(ist(9, 0))
    web = web_for("OPS")
    web.post("/gate/unexpected", {"facility_id": w_.facility_id, "truck_registration": HOSTILE, "driver_name": HOSTILE})
    web.post("/board/pickup", {"shipment_id": sid, "departure_local": "bad", "reported_order_reference": HOSTILE})
    pages = [web.get("/board", facility_id=w_.facility_id), web.get("/approvals", facility_id=w_.facility_id),
             web.get("/gate", facility_id=w_.facility_id), web.get("/escalations"),
             web.get("/timeline", facility_id=w_.facility_id), web.get(f"/gate/card/{sid}", facility_id=w_.facility_id),
             web.get("/gate/find", q="Driver", facility_id=w_.facility_id)]
    for p in pages:
        assert p.status_code == 200
        assert "<script>alert" not in p.text, p.url
    joined = "".join(p.text for p in pages)
    assert "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;" in joined
    # login error page and the 404 page echo nothing hostile either
    assert "<script>alert" not in web.get("/x/" + "%3Cscript%3Ealert(1)%3C/script%3E").text
    assert claim in pages[1].text
