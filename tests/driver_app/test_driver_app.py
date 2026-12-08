"""Gradio driver chat (driver_app): handlers driven directly; the api is the real FastAPI app on the test DB with the
fake LLM, reached through starlette's TestClient (an httpx.Client: no network)."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from driver_app.app import build_app
from driver_app.client import SIGNIN_FAILED, ApiClient, ApiError
from setuhaul.agent import Deps, build_runner
from setuhaul.api import create_app
from setuhaul.llm import ScriptedFakeModel, say
from tests.agent_rig import *  # noqa: F401,F403
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import ist

ROOT = Path(__file__).resolve().parents[2]
XSS = "<img src=x onerror=window.__xss=1>"


class Delegate:
    provider, model_id = "fake", "scripted"

    def __init__(self):
        self.model = ScriptedFakeModel([say("OK.")] * 50)

    def invoke(self, messages, tools):
        return self.model.invoke(messages, tools)


class Stack:
    def __init__(self, rig):
        self.rig = rig
        self.settings = rig.s.model_copy(update={"password_scrypt_n": 2**10})
        self.app = create_app(engine=rig.e, clock=rig.c, settings=self.settings)
        self.delegate = Delegate()
        _, self.app.state.chat_run = build_runner(Deps(rig.e, rig.c, self.settings, self.delegate), rig.saver)
        self.sent: list[dict] = []  # headers of every request the driver service made
        self.http = TestClient(self.app, base_url="http://api", follow_redirects=False)
        self.http.event_hooks["request"].append(
            lambda r: self.sent.append({"method": r.method, "path": r.url.path, **dict(r.headers)}))
        self.client = ApiClient("http://api", http=self.http, retries=0)
        self.demo, self.h = build_app(self.client)

    def credentials(self, sid):
        from tests.test_channel import new_code, reg_of
        return new_code(self.rig, sid), reg_of(self.rig, sid)

    def reply(self, text):
        self.delegate.model = ScriptedFakeModel([say(text)] * 50)


REQ = SimpleNamespace(headers={"x-forwarded-for": "198.51.100.9"}, client=SimpleNamespace(host="172.28.0.10"))


def flat(out) -> str:
    """Every value a handler returned, as one string (what the browser would receive)."""
    return repr(out)


@pytest.fixture
def stack(rig):
    return Stack(rig)


def signed_in(stack, sid=None, reply=None):
    sid = sid or stack.rig.w.shipments(1, eta_hour=7.5)[0]
    code, truck = stack.credentials(sid)
    if reply:
        stack.reply(reply)
    out = stack.h.signin(code, truck, {}, REQ)
    assert out[0].get("token"), flat(out)
    return sid, out


def test_signin_ok_shows_chat_and_keeps_token_in_state_only(stack):
    _, out = signed_in(stack)
    token = out[0]["token"]
    assert out[2]["visible"] is True and out[1]["visible"] is False
    assert "No booking yet" in out[5]
    assert token not in flat(out[1:]), "session token leaked into a rendered output"


def test_wrong_code_wrong_truck_and_lockout_read_the_same(stack):
    sid = stack.rig.w.shipments(1)[0]
    code, truck = stack.credentials(sid)
    bad_code = stack.h.signin("000000" if code != "000000" else "111111", truck, {}, REQ)
    bad_truck = stack.h.signin(code, "NOT-A-TRUCK", {}, REQ)
    assert bad_code[3] == bad_truck[3] == SIGNIN_FAILED
    assert bad_code[0] == {} and bad_code[1]["visible"] is True
    for _ in range(stack.settings.handover_code_max_attempts + 1):
        locked = stack.h.signin("123456", "NOPE", {}, REQ)
    assert locked[3] == SIGNIN_FAILED


def test_chat_round_trip_and_headers_sent_to_the_api(stack):
    _, out = signed_in(stack, reply="Hello, how can I help?")
    token = out[0]["token"]
    res = stack.h.send("hello", out[0], REQ)
    texts = [m["content"] for m in res[4]["value"]]
    assert any("Hello, how can I help?" in t for t in texts) and "hello" in texts
    assert res[-1]["value"] == ""  # message box cleared
    posts = [r for r in stack.sent if r["method"] == "POST"]
    assert posts and all(r.get("idempotency-key") for r in posts)
    assert all(len(r["traceparent"].split("-")) == 4 for r in stack.sent)
    assert all(r.get("x-forwarded-for") == "198.51.100.9" for r in stack.sent if not r["path"].endswith("/config"))
    assert all(r.get("authorization") == f"Bearer {token}" for r in stack.sent if r["path"].endswith(("chat", "messages")))


def test_confirmed_only_when_the_api_says_confirmed(stack):
    rig = stack.rig
    sid = rig.w.shipments(1, eta_hour=7.5)[0]
    code, truck = stack.credentials(sid)
    rig.book(sid, 10, confirm=False)  # HELD -> REQUESTED, ops has not confirmed
    out = stack.h.signin(code, truck, {}, REQ)
    assert "not confirmed" in out[5] and "Confirmed by ops" not in out[5]
    rig.confirm_all(sid)
    card = stack.h.refresh(out[0], REQ)[5]
    assert "Confirmed by ops" in card and "not confirmed" not in card


def test_driver_a_cannot_read_driver_b_thread(stack):
    a, b = stack.rig.w.shipments(2)
    _, oa = signed_in(stack, a)
    _, ob = signed_in(stack, b)
    stack.reply("a-reply")
    stack.h.send("from a", oa[0], REQ)
    stack.reply("b-reply")
    stack.h.send("from b", ob[0], REQ)
    b_thread = stack.rig.one("SELECT thread_id FROM chat_threads WHERE shipment_id = :s", s=b)
    with pytest.raises(ApiError) as err:
        stack.client.thread_messages(oa[0]["token"], b_thread)
    assert err.value.status == 403
    assert "b-reply" not in flat(stack.h.refresh(oa[0], REQ))


def test_session_token_never_in_outputs_or_logs(stack, caplog):
    caplog.set_level(logging.DEBUG)
    _, out = signed_in(stack, reply="fine")
    token = out[0]["token"]
    outs = [stack.h.send("hi", out[0], REQ), stack.h.refresh(out[0], REQ)]
    sign_out = stack.h.signout(out[0], REQ)
    for o in outs + [sign_out]:
        assert token not in flat(o[1:])
    assert token not in caplog.text
    assert sign_out[0] == {}
    after = stack.h.refresh({"token": token}, REQ)  # revoked through the api: the old token is dead
    assert after[1]["visible"] is True and "ended" in after[3]


def test_xss_in_bot_and_driver_text_renders_as_text(stack):
    _, out = signed_in(stack, reply=XSS)
    res = stack.h.send(XSS, out[0], REQ)
    assert res[4]["value"]
    for m in res[4]["value"]:
        assert "<img" not in m["content"] and "&lt;img" in m["content"]
    comps = [c for c in stack.demo.blocks.values() if type(c).__name__ in ("Chatbot", "Markdown")]
    assert comps and all(c.sanitize_html for c in comps)
    assert not any(c.allow_tags for c in comps if type(c).__name__ == "Chatbot")


def test_friendly_errors(stack):
    _, out = signed_in(stack)
    assert "too long" in stack.h.send("x" * 5000, out[0], REQ)[6]
    with pytest.raises(ApiError) as e:
        stack.client.chat("not-a-valid-token")
    assert e.value.session_ended and "sign in again" in e.value.message


def test_no_database_driver_is_importable_from_driver_app():
    code = ("import sys, driver_app, driver_app.app, driver_app.client, driver_app.__main__\n"
            "bad = [n for n in sys.modules if n.split('.')[0] in ('sqlalchemy', 'psycopg', 'psycopg2', 'setuhaul')]\n"
            "print('BAD', bad); sys.exit(1 if bad else 0)")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert r.returncode == 0, r.stdout + r.stderr


def test_health_routes_and_root_path(stack):
    from driver_app.__main__ import make_app
    with TestClient(make_app(client=stack.client, root_path="/driver")) as c:
        assert c.get("/healthz").json() == {"status": "ok"}
        assert c.get("/driver/healthz").status_code == 200


# ------------------------------------------------------------------------------------------------ option picker
def _slots(out):
    """(action buttons, chips, dropdown, pick) out of a render() result."""
    from driver_app.app import MAX_BUTTONS, MAX_CHIPS
    a = 7
    return out[a:a + MAX_BUTTONS], out[a + MAX_BUTTONS:a + MAX_BUTTONS + MAX_CHIPS], out[a + MAX_BUTTONS + MAX_CHIPS], out[a + MAX_BUTTONS + MAX_CHIPS + 1]


def test_two_options_render_as_chips_apart_from_the_action_buttons(stack):
    from driver_app.app import View
    opts = [("1 · D1 · Tue 8 Dec 06:00–07:45", "Option 1 (D1, Tue 8 Dec 06:00–07:45)"),
            ("2 · D2 · Tue 8 Dec 08:00–09:45", "Option 2 (D2, Tue 8 Dec 08:00–09:45)")]
    out = stack.h.render({}, View(True, buttons=[("Report a delay", "I am delayed")], options=opts))
    actions, chips, dd, pick = _slots(out)
    assert actions[0]["value"] == "Report a delay" and actions[0]["visible"] and not actions[1]["visible"]
    assert [c.get("value") for c in chips[:2]] == [o[0] for o in opts] and chips[2]["visible"] is False
    assert dd["visible"] is False and pick["visible"] is False


def test_no_options_hides_chips_and_dropdown(stack):
    from driver_app.app import View
    _, chips, dd, pick = _slots(stack.h.render({}, View(True)))
    assert not any(c["visible"] for c in chips) and dd["visible"] is False and pick["visible"] is False


def test_more_than_three_options_use_dropdown_and_pick_sends_the_choice(stack):
    from setuhaul.llm import ScriptedFakeModel, call
    sid, out = signed_in(stack)
    stack.delegate.model = ScriptedFakeModel([call("search_window_options"),
                                              call("search_window_options", {"after": ist(11).isoformat()}),
                                              say("Here are the windows. Which one?"), say("Noted.")])
    res = stack.h.send("I will be late", out[0], REQ)
    actions, chips, dd, pick = _slots(res)
    assert dd["visible"] is True and pick["visible"] is True and not any(c["visible"] for c in chips)
    labels = [c[0] for c in dd["choices"]]
    assert len(labels) > 3 and labels[0].startswith("1 · D") and labels[-1].startswith(f"{len(labels)} · D")
    choice = dd["choices"][4][1]
    assert choice.startswith("Option 5 (")
    res2 = stack.h.pick(choice, res[0], REQ)
    assert choice in [m["content"] for m in res2[4]["value"]]  # the exact text went to the chat
    assert stack.h.pick("Option 99 (forged)", res2[0], REQ)[0] == res2[0]  # not in the api's list: nothing is sent
    assert "Option 99" not in flat(stack.h.refresh(res2[0], REQ))


# ---- instant send: step 1 (optimistic bubbles) then step 2 (the real send) ----
SKIP = {"__type__": "update"}  # gr.skip()


def _spy_send(stack):
    calls = []
    real = stack.client.send
    stack.client.send = lambda *a, **k: (calls.append(a), real(*a, **k))[1]
    return calls


def test_step1_shows_user_bubble_and_typing_dots_without_calling_the_api(stack):
    from driver_app.app import TYPING_HTML
    _, out = signed_in(stack, reply="Hi there")
    state = out[0]
    n_before = len(stack.sent)
    res = stack.h.begin_box("  I am late  ", state)
    msgs = res[4]["value"]
    assert msgs[-2] == {"role": "user", "content": "I am late"} and msgs[-1] == {"role": "assistant", "content": TYPING_HTML}
    assert res[-2]["value"] == "" and res[-1]["interactive"] is False and res[0]["pending"] is True
    assert len(stack.sent) == n_before  # no API call
    assert all(v == SKIP for v in stack.h.begin_box("   ", {"token": "x"}))  # empty text: no-op


def test_refresh_is_a_noop_while_pending_and_normal_after(stack):
    _, out = signed_in(stack)
    state = out[0]
    stack.h.begin_box("hello", state)
    res = stack.h.refresh(state, REQ)
    assert all(v == SKIP for v in res)  # gr.skip() everywhere: bubbles and dots stay
    state.pop("pending")
    assert stack.h.refresh(state, REQ)[4] != SKIP


def test_step2_replaces_the_optimistic_bubbles_with_the_api_render(stack):
    _, out = signed_in(stack, reply="Hello, how can I help?")
    state = out[0]
    stack.h.begin_box("hello", state)
    res = stack.h.finish_send(state, REQ)
    texts = [m["content"] for m in res[4]["value"]]
    assert "hello" in texts and any("Hello, how can I help?" in t for t in texts)
    assert not any("o-typing" in t for t in texts)
    assert res[-1]["interactive"] is True and "pending" not in res[0] and "pending_text" not in res[0]
    assert res[-2].get("value", None) in (None, "")  # box not refilled


def test_error_path_removes_typing_and_restores_the_text_to_the_box(stack):
    from driver_app.client import ApiError
    _, out = signed_in(stack)
    state = out[0]

    def boom(*a, **k):
        raise ApiError(503, "BUSY", "The chat is busy right now. Please send your message again in a moment.")
    stack.client.send = boom
    stack.h.begin_box("please help", state)
    res = stack.h.finish_send(state, REQ)
    assert not any("o-typing" in m["content"] for m in res[4]["value"])
    assert "busy right now" in res[6]
    assert res[-2]["value"] == "please help" and res[-1]["interactive"] is True and "pending" not in res[0]


def test_unexpected_exception_also_clears_the_dots(stack):
    _, out = signed_in(stack)
    state = out[0]
    stack.client.send = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    stack.h.begin_box("hi", state)
    res = stack.h.finish_send(state, REQ)
    assert not any("o-typing" in m["content"] for m in res[4]["value"]) and res[6]
    assert res[-2]["value"] == "hi" and "pending" not in res[0]


def test_second_send_while_pending_is_ignored(stack):
    _, out = signed_in(stack)
    state = out[0]
    calls = _spy_send(stack)
    assert stack.h.begin_box("one", state)[4] != SKIP
    again = stack.h.begin_box("two", state)  # Enter-spam / double click
    assert all(v == SKIP for v in again)
    stack.h.finish_send(state, REQ)
    assert len(calls) == 1
    # controller-level guard: a send already in flight for this token is ignored, not sent twice
    stack.h.controller._inflight.add(state["token"])
    view = stack.h.controller.send("three", state, "1.2.3.4")[1]
    assert view.ignored and len(calls) == 1


def test_quick_and_chip_steps_use_the_apis_own_text(stack):
    from driver_app.app import View
    _, out = signed_in(stack)
    state = out[0]
    res = stack.h.begin_label("Report a delay", state)
    assert res[4]["value"][-2]["content"] == "Report a delay"
    assert res[-2] == SKIP  # box untouched for button sends
    done = stack.h.finish_quick(99)(state, REQ)  # index beyond the api's list: nothing sent, dots gone
    assert not any("o-typing" in m["content"] for m in done[4]["value"]) and "pending" not in done[0]


# ---- a send is only ever started by begin_*: a stale page's misrouted event must not send ----
def test_finish_without_begin_never_sends(stack):
    _, out = signed_in(stack)
    state = out[0]
    calls = _spy_send(stack)
    n = len(out)
    for res in (stack.h.finish_send(state, REQ), stack.h.finish_quick(0)(state, REQ),
                stack.h.finish_chip(0)(state, REQ), stack.h.finish_pick("Option 1 (x)", state, REQ)):
        assert len(res) == n + 1 and res[-1]["interactive"] is True
    assert calls == [] and "pending" not in state


def test_begin_then_finish_sends_exactly_once(stack):
    _, out = signed_in(stack, reply="ok")
    state = out[0]
    calls = _spy_send(stack)
    stack.h.begin_box("hello", state)
    stack.h.finish_send(state, REQ)
    assert len(calls) == 1
    stack.h.finish_send(state, REQ)  # pending was cleared: a repeat does nothing
    assert len(calls) == 1


def test_build_route_and_head_carry_the_same_id_and_reload_script(stack):
    from driver_app.__main__ import make_app
    from driver_app.app import BUILD_ID, HEAD
    with TestClient(make_app(client=stack.client, root_path="/driver")) as c:
        for path in ("/driver/build", "/build"):
            r = c.get(path)
            assert r.status_code == 200 and r.text == BUILD_ID
    assert f"var id='{BUILD_ID}'" in HEAD and "location.reload()" in HEAD and "/build" in HEAD
