"""100 driver actors over the real driver HTTP API (the one driver_app uses): sign in with handover code + truck, then a
3-4 message chat each with random think time. Message TEXT is never recorded; only status, timing and outcome codes."""
from __future__ import annotations

import asyncio
import random
import time
import uuid

import httpx

from scripts.loadtest.common import Ctx, Order, Recorder

LOST_WORDS = ("no longer", "taken", "not available", "no window", "could not find", "passed this to")


async def _timed(rec: Recorder, kind: str, fn, **tags):
    t = time.perf_counter()
    try:
        r = await fn()
        rec.record(kind, (time.perf_counter() - t) * 1000, r.status_code, **tags)
        return r
    except httpx.TimeoutException:
        rec.record(kind, (time.perf_counter() - t) * 1000, "timeout", **tags)
    except httpx.HTTPError as e:
        rec.record(kind, (time.perf_counter() - t) * 1000, f"neterr:{type(e).__name__}", **tags)
    return None


class Driver:
    def __init__(self, ctx: Ctx, rec: Recorder, o: Order, rng: random.Random, think: tuple[float, float], timeout: float):
        self.ctx, self.rec, self.o, self.rng, self.think = ctx, rec, o, rng, think
        self.c = httpx.AsyncClient(base_url=ctx.web_url + "/api/v1/driver", timeout=timeout,
                                   limits=httpx.Limits(max_connections=5))
        self.csrf = ""

    async def pause(self):
        await asyncio.sleep(self.rng.uniform(*self.think))

    def ms(self, step: str, **extra):
        self.rec.event("milestone", shipment_id=self.o.shipment_id, step=step, **extra)

    async def signin(self) -> bool:
        r = await _timed(self.rec, "driver.signin", lambda: self.c.post("/signin", json={"code": self.o.handover_code,
                                                                                       "truck": self.o.truck}),
                         shipment_id=self.o.shipment_id)
        if r is None or r.status_code != 200:
            return False
        self.csrf = r.json().get("csrf_token", "")
        self.ms("signed_in")
        return True

    async def say(self, text: str, tag: str):
        """One chat turn: time to the agent's reply. Returns (reply_text|None, http status)."""
        body = {"client_message_id": uuid.uuid4().hex[:24], "text": text}
        r = await _timed(self.rec, "driver.turn", lambda: self.c.post("/messages", json=body, headers={"X-CSRF-Token": self.csrf}),
                         shipment_id=self.o.shipment_id, turn=tag)
        if r is None:
            return None, "timeout"
        try:
            j = r.json()
        except ValueError:
            return None, r.status_code
        return (j.get("reply") or ""), r.status_code

    async def chat(self):
        r = await _timed(self.rec, "driver.chat", lambda: self.c.get("/chat"), shipment_id=self.o.shipment_id)
        if r is None or r.status_code != 200:
            return None
        return r.json()

    async def delay_and_options(self, tag: str) -> list:
        mins = self.rng.choice([15, 20, 30, 35, 40, 45])
        self.ms("delay_reported", turn=tag)
        reply, st = await self.say(f"I am running about {mins} minutes late because of traffic.", tag)
        view = await self.chat()
        btns = (view or {}).get("option_buttons") or []
        if btns:
            self.ms("options_shown", turn=tag, n=len(btns))
        else:
            self.rec.event("no_options", shipment_id=self.o.shipment_id, turn=tag, http=st)
        return btns

    async def pick_and_hold(self, btns: list, tag: str) -> bool:
        """Pick an option (random among the first 3) and check the card; one retry when the window was lost."""
        for attempt in range(2):
            n = self.rng.randint(1, max(1, min(3, len(btns)))) if btns else 1
            reply, st = await self.say(f"I will take option {n}, please hold it.", f"{tag}.pick{attempt}")
            view = await self.chat()
            state = ((view or {}).get("card") or {}).get("state")
            if state == "HELD":
                self.ms("held", turn=tag, attempt=attempt)
                return True
            told = bool(reply) and any(w in reply.lower() for w in LOST_WORDS)
            self.rec.event("window_lost", shipment_id=self.o.shipment_id, state=state, http=st, told_clearly=told,
                           attempt=attempt)
            if attempt == 0:
                await self.pause()
                btns = (await self.delay_and_options(tag + ".retry"))
        return False

    async def run(self):
        o = self.o
        if not await self.signin():
            self.rec.event("driver_failed", shipment_id=o.shipment_id, stage="signin")
            return
        await self.pause()
        btns = await self.delay_and_options("t1")
        if not btns:
            return
        await self.pause()
        if not await self.pick_and_hold(btns, "t2"):
            return
        await self.pause()
        reply, st = await self.say("Please send it to ops.", "t3")
        view = await self.chat()
        state = ((view or {}).get("card") or {}).get("state")
        if state in ("REQUESTED", "CONFIRMED"):
            self.ms("requested", state=state)
        else:
            self.rec.event("request_failed", shipment_id=o.shipment_id, state=state, http=st)
            return
        roll = self.rng.random()
        await self.pause()
        if roll < 0.07:  # cancel-only: needs the explicit yes
            await self.say("I want to cancel my booking.", "t4.cancel")
            await self.pause()
            await self.say("Yes.", "t5.yes")
            view = await self.chat()
            self.ms("cancel_done", state=((view or {}).get("card") or {}).get("state"))
        elif roll < 0.15:  # swap: late again -> new options -> new hold -> send to ops
            btns = await self.delay_and_options("swap")
            if btns and await self.pick_and_hold(btns, "swap"):
                await self.pause()
                await self.say("Please send it to ops.", "swap.send")
                view = await self.chat()
                self.ms("swap_done", state=((view or {}).get("card") or {}).get("state"))
        elif roll < 0.40:  # facility status report (stored beside the official record, never moves a stage)
            await self.say("I am at the gate now.", "t4.gate")
            self.ms("driver_gate_report")
        await self.c.aclose()


async def run(ctx: Ctx, rec: Recorder, stop: asyncio.Event, ramp_s: float = 60.0, think=(2.0, 10.0),
              timeout: float = 240.0, seed: int = 7):
    rng = random.Random(seed)
    sem_done = []

    async def one(o: Order):
        d = Driver(ctx, rec, o, random.Random(rng.random()), think, timeout)
        await asyncio.sleep(d.rng.uniform(0, ramp_s))
        try:
            await d.run()
        except Exception as e:  # a harness bug must not stop the others
            rec.event("driver_crashed", shipment_id=o.shipment_id, error=type(e).__name__)
        finally:
            sem_done.append(1)

    await asyncio.gather(*(one(o) for o in ctx.orders))
    rec.event("drivers_done", n=len(sem_done))
