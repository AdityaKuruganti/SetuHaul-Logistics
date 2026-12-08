"""Code-owned offer list: numbering across searches, persisted with the reply, mapped back next turn, shown as a picker."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from sqlalchemy import text

from setuhaul import offers as OFF
from setuhaul.llm import call, say
from tests.agent_rig import *  # noqa: F401,F403
from tests.agent_rig import scripted
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import ist


# ------------------------------------------------------------------------------------------------ unit
def _opt(oid, hour, dock="D1"):
    return SimpleNamespace(option_id=oid, facility_id="F1", dock=dock, window_start=ist(hour), window_end=ist(hour, 45),
                           slot_count=3)


def test_numbering_continues_across_searches_and_duplicates_are_dropped():
    tz = lambda f: "Asia/Kolkata"  # noqa: E731
    first = OFF.add_offers([], [_opt("A", 6), _opt("B", 7)], tz)
    both = OFF.add_offers(first, [_opt("B", 7), _opt("C", 8, "D2"), _opt("A", 6)], tz)
    assert [(o["n"], o["option_id"]) for o in both] == [(1, "A"), (2, "B"), (3, "C")]
    assert both[2]["dock_code"] == "D2" and both[0]["timezone"] == "Asia/Kolkata"
    assert [o["n"] for o in first] == [1, 2]  # the earlier list is not mutated


def test_labels_are_facility_local():
    start = datetime(2026, 12, 8, 0, 30, tzinfo=timezone.utc)  # 06:00 IST
    end = datetime(2026, 12, 8, 2, 15, tzinfo=timezone.utc)
    assert OFF.button_label(7, "D6", start, end, "Asia/Kolkata") == "7 · D6 · Tue 8 Dec 06:00–07:45"
    assert OFF.button_text(7, "D6", start, end, "Asia/Kolkata") == "Option 7 (D6, Tue 8 Dec 06:00–07:45)"


# ------------------------------------------------------------------------------------------------ graph
def two_searches():
    return [call("search_window_options"), call("search_window_options", {"after": ist(11).isoformat()})]


def agent_msg(rig, sid, res=None):
    """The agent reply to the turn `res` (the FakeClock gives equal timestamps, so never order by time)."""
    return rig.one("SELECT chat_message_id FROM chat_messages WHERE external_message_id = :e", e=f"reply-to:{res.message_id}")


def test_two_searches_persist_one_numbered_list_and_next_turn_maps_option_4(rig):
    sid = rig.w.shipments(1, eta_hour=7.5)[0]
    model = scripted(*two_searches(), say("Here are the windows. Which one?"))
    res = rig.run(model, sid, "I will be late")
    assert res.outcome == "REPLIED"
    from tests.test_agent_graph import tool_msgs
    seen = [o["option_id"] for t in tool_msgs(model, 2) for o in t["options"]]
    rows = rig.q("SELECT * FROM chat_message_options WHERE message_id = :m ORDER BY n", m=agent_msg(rig, sid, res))
    assert [r["n"] for r in rows] == list(range(1, len(rows) + 1)) and len(rows) >= 4
    assert [r["option_id"] for r in rows] == list(dict.fromkeys(seen))  # tool-return order, de-duplicated
    assert all(r["timezone"] == "Asia/Kolkata" and r["slot_count"] >= 1 for r in rows)
    want = rows[3]["option_id"]

    # next turn: the model sees the mapping in its context and holds the option the driver named
    model2 = scripted(call("hold_window", {"option_id": want}), say("Held, not confirmed. Send to ops?"))
    res2 = rig.run(model2, sid, "Option 4", mid="MSG-OPT4-" + str(rig.w.n))
    system = model2.received[0][0][0].content
    assert f"4 -> {want}" in system and "options_last_offered" in system
    assert [t["outcome"] for t in res2.tool_log] == ["HELD"]
    assert rig.claims(sid, "HELD") == 1


def test_offer_list_is_reset_per_turn(rig):
    sid = rig.w.shipments(1, eta_hour=7.5)[0]
    r1 = rig.run(scripted(call("search_window_options"), say("Options below.")), sid, "late")
    first_msg = agent_msg(rig, sid, r1)
    res = rig.run(scripted(say("Anything else?")), sid, "thanks", mid="MSG-RESET-" + str(rig.w.n))
    assert res.outcome == "REPLIED"
    second = rig.one("SELECT chat_message_id FROM chat_messages WHERE external_message_id = :e", e=f"reply-to:{res.message_id}")
    assert second != first_msg
    assert rig.one("SELECT count(*) FROM chat_message_options WHERE message_id = :m", m=second) == 0
    assert rig.one("SELECT count(*) FROM chat_message_options WHERE message_id = :m", m=first_msg) >= 1


# ------------------------------------------------------------------------------------------------ view / api
def test_option_buttons_come_from_the_persisted_list_only_while_it_is_the_latest_message(rig):
    from setuhaul.auth.handover import DriverSession
    from setuhaul.channel import view as V
    sid = rig.w.shipments(1, eta_hour=7.5)[0]
    d = rig.driver(sid)
    r1 = rig.run(scripted(*two_searches(), say("Here are the windows.")), sid, "late")  # no word "option" in the reply
    ds = SimpleNamespace(driver_id=d, shipment_id=sid)
    with rig.e.connect() as c:
        v = V.chat_view(c, rig.c, rig.s, ds, f"THR-{d}")
        rows = OFF.load(c, agent_msg(rig, sid, r1))
    assert [b.n for b in v.option_buttons] == [r["n"] for r in rows] and len(rows) >= 4
    first = rows[0]
    b = v.option_buttons[0]
    assert b.label == OFF.button_label(1, first["dock_code"], first["window_start"], first["window_end"], "Asia/Kolkata")
    assert b.text.startswith("Option 1 (") and first["dock_code"] in b.text and ":" in b.label
    # a driver message after the offer: no buttons
    with rig.e.begin() as c:
        c.execute(text("INSERT INTO chat_messages (chat_message_id, thread_id, sender_type, message_text, message_ts) "
                       "VALUES ('MSG-LATER', :t, 'DRIVER', 'ok', :n)"), {"t": f"THR-{d}", "n": rig.c.now() + __import__('datetime').timedelta(minutes=1)})
    with rig.e.connect() as c:
        assert V.chat_view(c, rig.c, rig.s, ds, f"THR-{d}").option_buttons == []
