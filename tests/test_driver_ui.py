"""B10 driver app + ops takeover / handover-code UI smoke tests (FastAPI TestClient, fake LLM, real PostgreSQL)."""
from __future__ import annotations

import html
import re

import pytest
from fastapi.testclient import TestClient

from setuhaul.agent import Deps, build_runner
from setuhaul.api import create_app
from setuhaul.auth import create_user
from setuhaul.escalations import raise_escalation
from setuhaul.llm import ScriptedFakeModel, call, say
from tests.agent_rig import *  # noqa: F401,F403
from tests.agent_rig import first_option, scripted
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import NOW, key

HELD_REPLY = "Your window is held, not confirmed. Shall I send it to ops?"
PASSWORD = "correct-horse-battery"


class Phone:
    """A driver's browser: signs in with code + truck, reads the CSRF token from the page like a form would."""

    def __init__(self, rig, model, sid, settings=None):
        s = (settings or rig.s).model_copy(update={"password_scrypt_n": 2**10})
        self.rig, self.sid, self.model = rig, sid, model
        self.app = create_app(engine=rig.e, clock=rig.c, settings=s)
        self.holder = {"model": model}
        deps = Deps(rig.e, rig.c, s, _Delegate(self.holder))
        _, self.app.state.chat_run = build_runner(deps, rig.saver)
        self.c = TestClient(self.app, follow_redirects=False)
        self.csrf = ""

    def code(self):
        from tests.test_channel import new_code
        return new_code(self.rig, self.sid)

    def login(self, code=None, truck=None):
        truck = truck or self.rig.one("SELECT v.registration_number FROM shipments s JOIN vehicles v USING (vehicle_id) "
                                      "WHERE s.shipment_id = :s", s=self.sid)
        r = self.c.post("/driver/login", data={"code": code or self.code(), "truck": truck})
        if r.status_code == 303:
            self.csrf = csrf_of(self.c.get("/driver").text)
        return r

    def say(self, text, cmid=None, steps=None):
        if steps is not None:
            self.holder["model"] = steps
        return self.c.post("/driver/send", data={"text": text, "client_message_id": cmid or key("c"),
                                                 "csrf_token": self.csrf})


class _Delegate:
    """Lets a test swap the scripted model between messages without rebuilding the app."""
    provider = "fake"
    model_id = "scripted"

    def __init__(self, holder):
        self.holder = holder

    def invoke(self, messages, tools):
        return self.holder["model"].invoke(messages, tools)


def csrf_of(page: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', page) or re.search(r'"X-CSRF-Token": "([^"]+)"', page)
    return html.unescape(m.group(1)) if m else ""


@pytest.fixture
def phone(rig):
    made = []

    def factory(sid=None, model=None, settings=None):
        sid = sid or rig.w.shipments(1, eta_hour=7.5)[0]
        p = Phone(rig, model or scripted(), sid, settings)
        made.append(p)
        return p

    yield factory


def test_sign_in_send_and_see_the_reply_and_the_booking_card(rig, phone):
    p = phone(model=scripted(say("Hello, how can I help?")))
    assert p.c.get("/driver").status_code == 303  # not signed in -> sign-in page
    page = p.c.get("/driver/login")
    assert page.status_code == 200 and "Handover code" in page.text and "Truck number" in page.text
    assert p.login().status_code == 303
    chat = p.c.get("/driver")
    assert chat.status_code == 200 and "No booking yet" in chat.text and "Report a delay" in chat.text
    r = p.say("hello")
    assert r.status_code == 200 and "Hello, how can I help?" in r.text and "hello" in r.text
    assert 'hx-swap-oob="true"' in r.text  # the message box is renewed with a fresh client message id


def test_booking_card_says_held_not_confirmed_then_confirmed_only_when_the_db_does(rig, phone):
    sid = rig.w.shipments(1, eta_hour=7.5)[0]
    p = phone(sid)
    p.login()
    r = p.say("find me a slot", steps=scripted(call("search_window_options"), call("hold_window", first_option),
                                               say(HELD_REPLY)))
    assert HELD_REPLY in r.text and "Held for you, not confirmed yet" in r.text and 'data-state="HELD"' in r.text
    assert ">YES<" in r.text  # quick reply from code
    held = p.c.get("/driver/panel").text
    assert "Confirmed" not in held.replace("not confirmed", "")
    assert "Window" not in held and "Be at the gate by" not in held and "Dock" not in held and "Not sent to ops yet" in held
    p.say("yes", steps=scripted(call("request_booking"), say("Sent to ops, not confirmed yet.")))
    assert 'data-state="REQUESTED"' in p.c.get("/driver/panel").text
    req = p.c.get("/driver/panel").text
    assert "Sent to ops, waiting for confirmation" in req
    assert "Window" not in req and "Be at the gate by" not in req and "Dock" not in req and "Request sent to ops" in req
    rig.confirm_all(sid)
    panel = p.c.get("/driver/panel").text
    assert 'data-state="CONFIRMED"' in panel and "Dock" in panel and "Window" in panel and "Be at the gate by" in panel


def test_driver_cannot_read_another_drivers_thread(rig, phone):
    a, b = rig.w.shipments(2)
    pa, pb = phone(a, scripted(say("a-reply"))), phone(b, scripted(say("b-reply")))
    pa.login()
    pb.login()
    pa.say("from a")
    pb.say("from b")
    b_thread = rig.one("SELECT thread_id FROM chat_threads WHERE shipment_id = :s", s=b)
    a_thread = rig.one("SELECT thread_id FROM chat_threads WHERE shipment_id = :s", s=a)
    assert pa.c.get(f"/driver/threads/{b_thread}/messages").status_code == 403
    own = pa.c.get(f"/driver/threads/{a_thread}/messages")
    assert own.status_code == 200 and "a-reply" in own.text and "b-reply" not in own.text
    # JSON API: same rule, and the chat view never contains the other driver's text
    j = pa.c.get(f"/api/driver/threads/{b_thread}/messages")
    assert j.status_code == 403
    assert pa.c.get("/api/driver/threads/THR-does-not-exist/messages").status_code == 403
    assert "b-reply" not in pa.c.get("/driver/panel").text


def test_wrong_credentials_and_lockout_over_http(rig, phone):
    p = phone()
    code = p.code()
    r = p.c.post("/driver/login", data={"code": "000000" if code != "000000" else "111111", "truck": "nope"})
    assert r.status_code == 401 and "do not match" in r.text
    for _ in range(rig.s.handover_code_max_attempts):
        p.c.post("/driver/login", data={"code": "123456", "truck": "nope"})
    assert p.c.post("/driver/login", data={"code": "123456", "truck": "nope"}).status_code == 429
    p.c.post("/driver/login", data={"code": "1", "truck": "x"})  # malformed input never raises
    rig.c.advance(minutes=rig.s.handover_code_lockout_window_min + 1)
    try:
        assert p.login(code=code).status_code == 303
    finally:
        rig.c.set(NOW)


def test_logout_revokes_the_session(rig, phone):
    p = phone()
    p.login()
    sid_cookie = p.c.cookies.get("setuhaul_session")
    assert p.c.post("/driver/logout", data={"csrf_token": p.csrf}).status_code == 303
    assert p.c.get("/driver").status_code == 303
    p.c.cookies.set("setuhaul_session", sid_cookie)  # replaying the old cookie must not work
    assert p.c.get("/driver").status_code == 303
    assert rig.one("SELECT count(*) FROM portal_sessions WHERE revoked_at IS NOT NULL") >= 1


def test_csrf_is_required_to_send(rig, phone):
    p = phone()
    p.login()
    r = p.c.post("/driver/send", data={"text": "hi", "client_message_id": "c-csrf-1", "csrf_token": "wrong"})
    assert r.status_code == 403
    assert rig.one("SELECT count(*) FROM message_intake WHERE client_message_id = 'c-csrf-1'") == 0


def test_rate_limit_is_429_over_http_and_json(rig, phone):
    s = rig.s.model_copy(update={"driver_msg_rate_per_min": 2})
    p = phone(model=scripted(say("1"), say("2")), settings=s)
    p.login()
    assert p.say("one").status_code == 200 and p.say("two").status_code == 200
    r = p.say("three")
    assert r.status_code == 429 and "too fast" in r.text
    j = p.c.post("/api/driver/messages", json={"client_message_id": "c-json-9", "text": "four"},
                 headers={"X-CSRF-Token": p.csrf})
    assert j.status_code == 429 and j.json()["outcome"] == "RATE_LIMITED"


def test_json_api_sign_in_and_message(rig, phone):
    p = phone(model=scripted(say("json reply")))
    truck = rig.one("SELECT v.registration_number FROM shipments s JOIN vehicles v USING (vehicle_id) WHERE s.shipment_id = :s", s=p.sid)
    assert p.c.post("/api/driver/signin", json={"code": "999999", "truck": truck}).status_code == 401
    r = p.c.post("/api/driver/signin", json={"code": p.code(), "truck": truck})
    assert r.status_code == 200 and r.json()["shipment_id"] == p.sid
    h = {"X-CSRF-Token": r.json()["csrf_token"]}
    assert p.c.post("/api/driver/messages", json={"client_message_id": "c-j-1", "text": "hi"}).status_code == 403  # no CSRF
    ok = p.c.post("/api/driver/messages", json={"client_message_id": "c-j-1", "text": "hi"}, headers=h)
    assert ok.status_code == 200 and ok.json()["reply"] == "json reply"
    again = p.c.post("/api/driver/messages", json={"client_message_id": "c-j-1", "text": "hi"}, headers=h)
    assert again.json()["outcome"] == "REPLAYED" and again.json()["reply"] == "json reply"
    chat = p.c.get("/api/driver/chat").json()
    assert chat["card"]["state"] == "NONE" and [m["sender"] for m in chat["messages"]] == ["DRIVER", "AGENT"]


# ------------------------------------------------------------------------------------------------ ops side
def ops_browser(rig, app):
    c = TestClient(app, follow_redirects=False)
    name = f"ops-b10-{key()}"
    with rig.e.begin() as conn:
        create_user(conn, rig.c, username=name, password=PASSWORD, role="OPS")
    assert c.post("/login", data={"username": name, "password": PASSWORD}).status_code == 303
    token = csrf_of(c.get("/escalations").text)
    return c, token


def test_ops_generates_a_handover_code_once_and_the_driver_signs_in_with_it(rig, phone):
    p = phone(model=scripted(say("welcome")))
    c, token = ops_browser(rig, p.app)
    page = c.get(f"/shipments/{p.sid}")
    assert page.status_code == 200 and "Generate handover code" in page.text and 'id="handover-code"' not in page.text
    r = c.post(f"/shipments/{p.sid}/handover-code", data={"csrf_token": token, "idem": key("ui")})
    code = re.search(r'id="handover-code"[^>]*>(\d{6})<', r.text).group(1)
    assert r.headers["cache-control"] == "no-store"
    assert 'id="handover-code"' not in c.get(f"/shipments/{p.sid}").text  # shown once
    assert c.post(f"/shipments/{p.sid}/handover-code", data={"idem": key("ui")}).status_code == 403  # CSRF
    assert p.login(code=code).status_code == 303
    assert p.say("hello").status_code == 200


def test_ops_takeover_panel_reply_and_release_end_to_end(rig, phone):
    p = phone(model=scripted(say("bot answer")))
    p.login()
    p.say("hello")
    thread_id = rig.one("SELECT thread_id FROM chat_threads WHERE shipment_id = :s", s=p.sid)
    with rig.e.begin() as conn:
        esc = raise_escalation(conn, rig.c, trigger_code="E4", trigger_detail="TEST", shipment_id=p.sid,
                               handoff={"summary_code": "TEST_B10", "facts": {}}, dedupe_key=f"b10-ui-{key()}",
                               driver_id=rig.driver(p.sid), thread_id=thread_id)
    c, token = ops_browser(rig, p.app)
    page = c.get("/escalations")
    assert f'data-thread="{thread_id}"' in page.text and "Take over chat" in page.text
    form = {"csrf_token": token, "idem": key("ui")}
    r = c.post(f"/threads/{thread_id}/takeover", data={**form, "idem": key("ui")})
    assert r.status_code == 200 and "taken over" in r.text and "Release to bot" in r.text
    # the driver's next message goes to ops, the LLM is not called, and the driver sees the notice
    p.holder["model"] = scripted()
    m = p.say("any news?")
    assert m.status_code == 200 and "handling this chat" in m.text and p.holder["model"].calls_made == 0
    r = c.post(f"/threads/{thread_id}/message", data={**form, "idem": key("ui"), "message": "Ops here: gate 3 is open"})
    assert r.status_code == 200 and "gate 3 is open" in r.text
    assert "Ops here: gate 3 is open" in p.c.get("/driver/panel").text
    r = c.post(f"/threads/{thread_id}/release", data={**form, "idem": key("ui")})
    assert "Take over chat" in r.text
    p.holder["model"] = scripted(say("bot is back"))
    assert "bot is back" in p.say("hello again").text
    assert rig.one("SELECT count(*) FROM escalations WHERE escalation_id = :e", e=esc) == 1
