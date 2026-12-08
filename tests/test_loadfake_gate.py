"""The load-test stand-in LLM can only be built with its own env switch, never in production."""
import pytest

from setuhaul.config import Settings
from setuhaul.llm.factory import build_model
from setuhaul.llm.loadfake import ENABLE_ENV, LoadFakeModel


def _s(**kw):
    return Settings(llm_provider="loadfake", **kw)


def test_refused_without_env_switch(monkeypatch):
    monkeypatch.delenv(ENABLE_ENV, raising=False)
    with pytest.raises(ValueError, match="disabled"):
        build_model(_s())


def test_refused_with_wrong_switch_value(monkeypatch):
    monkeypatch.setenv(ENABLE_ENV, "true")
    with pytest.raises(ValueError):
        build_model(_s())


def test_refused_in_production_even_with_switch(monkeypatch):
    monkeypatch.setenv(ENABLE_ENV, "1")
    with pytest.raises(ValueError):
        build_model(_s(app_env="production", session_secret="x" * 40))


def test_built_with_switch(monkeypatch):
    monkeypatch.setenv(ENABLE_ENV, "1")
    assert isinstance(build_model(_s()), LoadFakeModel)


def test_default_provider_is_not_loadfake():
    assert Settings().llm_provider != "loadfake"


def test_loadfake_replies_pass_the_output_guard():
    """The stand-in must not trip the real output guard (a blocked reply would escalate every driver)."""
    from setuhaul.agent import guards as G
    from setuhaul.llm.loadfake import LoadFakeModel
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    import json
    opt = {"option_id": "OPT-abcdefgh", "dock": "L3", "window_start": "2026-12-07T19:30:00+05:30",
           "window_end": "2026-12-07T20:15:00+05:30", "slot_count": 3}
    out = {"outcome": "OPTIONS", "options": [opt]}
    m = LoadFakeModel()
    msgs = [HumanMessage(content="I am running 30 minutes late"),
            AIMessage(content="", tool_calls=[{"name": "search_window_options", "args": {}, "id": "c1", "type": "tool_call"}]),
            ToolMessage(content=json.dumps(out), tool_call_id="c1")]
    # the turn's earlier record_eta_update result sits first in a real run; only the last tool result matters here
    text, calls = m.plan(msgs)
    assert not calls
    facts = G.collect_facts(out)
    assert G.check_reply(text, facts=facts, driver_text="I am running 30 minutes late") == []
    for t in ("Do you want me to pass this to the ops team?", "Your window is held, not confirmed. Shall I send it to ops?"):
        assert G.check_reply(t, facts={"times": set(), "docks": set(), "statuses": {"HELD"}}, driver_text="x") == []
