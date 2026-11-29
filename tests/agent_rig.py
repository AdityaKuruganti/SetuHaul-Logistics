"""Shared B9 test rig: a world, a Postgres checkpointer and a way to run driver messages through the graph with a
scripted fake LLM. Used by the path tests and by the scenario eval harness."""
from __future__ import annotations

import itertools
from datetime import timedelta

import pytest
from sqlalchemy import text

from setuhaul.agent import Deps, build_runner, make_checkpointer
from setuhaul.agent_tools import encode_option_id
from setuhaul.llm import ScriptedFakeModel, last_tool_json
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import NOW, OPS_ACTOR, ist, key

_mid = itertools.count(1)


@pytest.fixture(scope="module")
def saver(cap_engine):
    saver, pool = make_checkpointer(cap_engine)
    yield saver
    pool.close()


def first_option(messages):
    return {"option_id": last_tool_json(messages, "search_window_options")["options"][0]["option_id"]}


class Rig:
    def __init__(self, world, engine, clock, settings, saver):
        self.w, self.e, self.c, self.s, self.saver = world, engine, clock, settings, saver

    def driver(self, sid: str) -> str:
        return f"DRV-{sid.split('SHP-')[1]}"

    def run(self, model, sid_or_driver: str, text_in: str, *, settings=None, mid=None, thread=None):
        driver = sid_or_driver if sid_or_driver.startswith("DRV") else self.driver(sid_or_driver)
        deps = Deps(self.e, self.c, settings or self.s, model)
        _, run = build_runner(deps, self.saver)
        return run(driver_id=driver, thread_id=thread or f"THR-{driver}", text_in=text_in,
                   message_id=mid or f"MSG-B9-{self.w.n}-{next(_mid)}")

    def q(self, sql: str, **p):
        with self.e.connect() as c:
            return c.execute(text(sql), p).mappings().all()

    def one(self, sql: str, **p):
        with self.e.connect() as c:
            return c.execute(text(sql), p).scalar_one()

    def claims(self, sid: str, status: str | None = None) -> int:
        return self.one("SELECT count(*) FROM capacity_claims WHERE shipment_id = :s AND (CAST(:st AS text) IS NULL OR status = :st)",
                        s=sid, st=status)

    def confirm_all(self, sid: str) -> None:
        from setuhaul import capacity as cap
        cid = self.one("SELECT claim_id::text FROM capacity_claims WHERE shipment_id = :s AND run_index = 0 "
                       "AND status = 'REQUESTED'", s=sid)
        r = cap.confirm_booking(self.e, self.c, self.s, actor=OPS_ACTOR, idempotency_key=key(), claim_id=cid)
        assert r.outcome == "CONFIRMED", r

    def book(self, sid: str, hour: int, *, confirm: bool = True) -> str:
        """Set up a booking through the real agent tools (HELD -> REQUESTED, then ops confirms when `confirm`)."""
        from setuhaul.agent_tools import ToolContext, call_tool
        d = self.driver(sid)
        with self.e.begin() as c:
            c.execute(text("INSERT INTO chat_threads (thread_id, driver_id, shipment_id, opened_at, thread_status, thread_intent) "
                           "VALUES (:t, :d, NULL, :n, 'OPEN', 'UNKNOWN') ON CONFLICT DO NOTHING"),
                      {"t": f"THR-{d}", "d": d, "n": NOW})
        ctx = lambda m: ToolContext(engine=self.e, clock=self.c, settings=self.s, driver_id=d, thread_id=f"THR-{d}", message_id=m)  # noqa: E731
        h = call_tool(ctx(f"MSG-SETUP-H-{sid}"), "hold_window", {"option_id": self.option(hour)})
        assert h.outcome == "HELD", h
        r = call_tool(ctx(f"MSG-SETUP-R-{sid}"), "request_booking", {})
        assert r.outcome == "REQUESTED", r
        if confirm:
            self.confirm_all(sid)
        return h.claim_id

    def option(self, hour):
        return encode_option_id(self.w.facility_id, ist(hour))


@pytest.fixture
def rig(world, make_world, cap_engine, clock, settings, saver):
    r = Rig(world, cap_engine, clock, settings, saver)
    r.make_world = make_world
    return r


def scripted(*steps) -> ScriptedFakeModel:
    return ScriptedFakeModel(list(steps))


__all__ = ["Rig", "first_option", "rig", "saver", "scripted", "timedelta", "NOW", "ist"]
