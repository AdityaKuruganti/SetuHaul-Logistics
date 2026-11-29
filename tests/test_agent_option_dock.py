"""Option ids pin the dock; the search tool and the ops console share one engine. Real PostgreSQL, FakeClock."""
from __future__ import annotations

from pathlib import Path

from setuhaul.agent_tools import decode_option_id
from setuhaul.scheduling.suggest import suggest_slots
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import ist
from tests.test_agent_tools import kit, two  # noqa: F401  (fixtures)


def test_system_prompt_has_no_fixed_hour_block_wording():
    text_ = (Path(__file__).parents[1] / "src/setuhaul/agent/prompts/system.md").read_text(encoding="utf-8").lower()
    assert "one-hour" not in text_ and "hour block" not in text_ and "1-hour" not in text_


def test_tool_output_has_dock_date_slots_reasons_best(kit, two):
    sid, _ = two
    out = kit.call("search_window_options", sid)
    assert out.outcome == "OPTIONS" and out.best_option_id == out.options[0].option_id
    for o in out.options:
        assert o.dock and o.date == o.window_start.date().isoformat() and o.slot_count >= 1
        assert o.slot_minutes and o.run_minutes == o.slot_count * o.slot_minutes and o.reasons
        assert decode_option_id(o.option_id)[2] is not None
    assert [o.rank for o in out.options] == list(range(1, len(out.options) + 1))


def test_no_options_returns_real_reason_codes(kit, two):
    sid, _ = two
    out = kit.call("search_window_options", sid, {"after": ist(9, day=20).isoformat()})
    assert out.outcome == "NO_FEASIBLE_WINDOW" and out.reasons and "NO_FREE_FEASIBLE_RUN" not in out.reasons
    assert out.best_option_id is None


def test_hold_claims_the_dock_named_in_the_option(kit, two):
    sid, other = two
    out = kit.call("search_window_options", sid)
    start = out.options[0].window_start
    same = [o for o in out.options if o.window_start == start]
    assert len(same) >= 2, "world has 3 docks: several options share a start"
    second = same[1]
    held = kit.call("hold_window", sid, {"option_id": second.option_id})
    assert held.outcome == "HELD"
    dock_id = decode_option_id(second.option_id)[2]
    assert kit.w.one("SELECT s.dock_id d FROM capacity_claims c JOIN appointment_slots s ON s.slot_id = c.slot_id "
                     "WHERE c.claim_id = :c", c=held.claim_id)["d"] == dock_id
    # that dock's run is gone for another load: typed refusal, no fallback to another dock
    again = kit.call("hold_window", other, {"option_id": second.option_id})
    assert again.outcome != "HELD" and again.claim_id is None
    assert kit.w.count("capacity_claims", "shipment_id = :s", s=other) == 0


def test_tool_and_ops_engine_agree(kit, two):
    sid, _ = two
    out = kit.call("search_window_options", sid)
    with kit.e.connect() as conn:
        found = suggest_slots(conn, sid, kit.c.now(), kit.s, limit=kit.s.max_options_shown)
    assert [(o.dock, o.window_start, o.slot_count) for o in out.options] == [
        (o["dock_code"], o["window_start"].astimezone(o_tz := out.options[0].window_start.tzinfo), o["slot_count"])
        for o in found["options"]]
