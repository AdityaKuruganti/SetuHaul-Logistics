"""B6: propose_priority_moves and facility_schedule (both read-only advice) on synthetic worlds and the seed."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text

from setuhaul import capacity as cap
from setuhaul.capacity import reschedule as RS
from setuhaul.capacity import results as R
from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from setuhaul.ledger import write_audit
from setuhaul.scheduling import facility_schedule, propose_priority_moves
from tests.capacity_fixtures import *  # noqa: F401,F403
from tests.capacity_fixtures import DRIVER_OF, NOW, OPS_ACTOR, ist, key
from tests.conftest import SEED_CLOCK_START
from tests.test_capacity_bookings import Ctx
from tests.test_scheduling_reschedule import default_priority, gate_in, set_priority


class Board:
    """One dock, slots 08-14. N1 (LOW) 09:00, N2 (NORMAL) 10:00, N3 (NORMAL) 11:00. Slot 08:00 is blocked so every
    alternative is later: free slots are 12:00 and 13:00. P is CRITICAL with no booking."""

    def __init__(self, make_world, cap_engine, clock, settings, *, slot_minutes=60, hours=range(8, 14),
                 n_unload=45, p_unload=45, block_first=True):
        self.w = make_world(docks=1, hours=hours, slot_minutes=slot_minutes)
        self.ctx = Ctx(self.w, cap_engine, clock, settings)
        self.e, self.c, self.s = cap_engine, clock, settings
        self.sid, self.claim = {}, {}
        for name, prio, hour in (("N1", "LOW", 9), ("N2", "NORMAL", 10), ("N3", "NORMAL", 11)):
            (self.sid[name],) = self.w.shipments(1, unload_min=n_unload)
            set_priority(self.w, self.sid[name], prio)
            self.claim[name] = self.ctx.booked(self.sid[name], hour)
        (self.p,) = self.w.shipments(1, unload_min=p_unload)
        set_priority(self.w, self.p, "CRITICAL")
        if block_first:
            self.w.set_slot_status(0, 8, "BLOCKED")

    def propose(self, *, p=None, now=None, settings=None):
        with self.e.connect() as c:
            return propose_priority_moves(c, p or self.p, self.w.facility_id, now or self.c.now(), settings or self.s)

    def names(self, items):
        back = {v: k for k, v in self.sid.items()}
        return [back.get(i.shipment_id, i.shipment_id) for i in items]


@pytest.fixture
def board(make_world, cap_engine, clock, settings):
    return Board(make_world, cap_engine, clock, settings)


def excluded(prop, board):
    return {n: x for n, x in zip(board.names(prop.excluded), prop.excluded)}


# ---------------------------------------------------------------------------------------------- ranking of candidates

def test_candidates_are_ranked_lower_priority_then_no_reason_then_smallest_delay(board):
    prop = board.propose()
    assert prop.outcome == R.OK and not prop.excluded
    assert board.names(prop.candidates) == ["N1", "N3", "N2"]  # LOW first; then NORMAL by delay (+60 before +120)
    n1, n3, n2 = prop.candidates
    assert [c.delay_min for c in prop.candidates] == [180, 60, 120]
    assert n1.alternative.window_start == ist(12) and n3.alternative.window_start == ist(12)
    assert n1.priority_slot_ids == (board.w.slot(0, 9),) and n1.priority_slot_count == 1
    assert set(n1.score) >= {"n_priority_rank", "needs_reason", "delay_min", "n_eta", "order"}
    assert prop.free_window_available is True  # 12:00 / 13:00 are free for P as well: context only


def test_later_eta_goes_first_among_equals(board):
    with board.e.begin() as c:  # N2 is further away than N3, so it has more slack
        c.execute(text("UPDATE shipments SET original_eta_ts = :t WHERE shipment_id = :s"),
                  {"t": ist(5, 55), "s": board.sid["N2"]})
        c.execute(text("UPDATE shipments SET original_eta_ts = :t WHERE shipment_id = :s"),
                  {"t": ist(5, 0), "s": board.sid["N3"]})
    # make the delays equal: only one free slot, 12:00, so N2 (+120) and N3 (+60) still differ; compare the key
    prop = board.propose()
    scores = {n: x.score for n, x in zip(board.names(prop.candidates), prop.candidates)}
    assert scores["N2"]["n_eta"] > scores["N3"]["n_eta"]


def test_a_booking_that_needs_a_reason_ranks_behind_one_that_does_not(board):
    gate_in(board.w, board.sid["N3"])
    prop = board.propose()
    assert board.names(prop.candidates) == ["N1", "N2", "N3"]  # N3 would have been second on delay alone
    n3 = prop.candidates[-1]
    assert n3.needs_reason and n3.reason_codes == ("AT_GATE",)
    assert not prop.candidates[0].needs_reason


def test_under_notice_needs_a_reason(board, clock):
    clock.set(ist(8, 30))  # N1 starts in 30 minutes; N2 in 90; N3 in 150
    prop = board.propose()
    by = {n: c for n, c in zip(board.names(prop.candidates), prop.candidates)}
    assert by["N1"].reason_codes == ("UNDER_NOTICE",) and by["N1"].needs_reason
    assert by["N2"].needs_reason is False and by["N3"].needs_reason is False
    assert board.names(prop.candidates) == ["N1", "N3", "N2"]  # lower priority still first


def test_a_slot_that_already_started_cannot_be_given_to_the_priority_load(board, clock):
    clock.set(ist(9, 30))  # N1's slot is half over: P cannot start in the past
    prop = board.propose()
    assert excluded(prop, board)["N1"].excluded_reason == "PRIORITY_RUN_NOT_FEASIBLE"


# ---------------------------------------------------------------------------------------------- exclusions (9b)

def test_excluded_priority_defaulted(board):
    default_priority(board.w, board.sid["N2"])
    prop = board.propose()
    assert excluded(prop, board)["N2"].excluded_reason == "PRIORITY_DEFAULTED"
    assert board.names(prop.candidates) == ["N1", "N3"]


def test_excluded_unloading(board):
    cap.start_unloading(board.e, board.c, board.s, actor=OPS_ACTOR, idempotency_key=key(), claim_id=board.claim["N3"])
    prop = board.propose()
    assert excluded(prop, board)["N3"].excluded_reason == "UNLOADING"
    assert board.names(prop.candidates) == ["N1", "N2"]


def test_excluded_no_free_alternative(board):
    board.w.set_slot_status(0, 12, "BLOCKED")
    board.w.set_slot_status(0, 13, "BLOCKED")
    prop = board.propose()
    assert not prop.candidates
    assert {x.excluded_reason for x in prop.excluded} == {"NO_ALTERNATIVE"} and len(prop.excluded) == 3
    board.w.set_slot_status(0, 13, "OPEN")  # one free alternative is enough
    assert len(board.propose().candidates) == 3


def test_excluded_already_moved_today_but_not_yesterday(board, cap_engine):
    def audit(when):
        with cap_engine.begin() as c:
            write_audit(c, FakeClock(when), action="PRIORITY_RESCHEDULE", entity_type="capacity_claim",
                        entity_id="x", shipment_id=board.sid["N2"])
    audit(ist(5, 0, day=9))  # yesterday
    assert "N2" in board.names(board.propose().candidates)
    audit(ist(5, 0))  # today
    prop = board.propose()
    assert excluded(prop, board)["N2"].excluded_reason == "MOVED_TODAY"
    assert board.propose(settings=Settings(max_moves_per_booking_per_day=2)).excluded == ()


def test_excluded_not_strictly_lower_priority(board):
    set_priority(board.w, board.sid["N2"], "CRITICAL")
    set_priority(board.w, board.sid["N3"], "HIGH")
    prop = board.propose(settings=Settings(priority_reschedule_min_priority="HIGH"))
    assert excluded(prop, board)["N2"].excluded_reason == "NOT_LOWER_PRIORITY"
    assert "N3" in board.names(prop.candidates)  # HIGH < CRITICAL


def test_excluded_when_the_priority_load_does_not_fit_the_run(board):
    with board.w.engine.begin() as c:
        c.execute(text("UPDATE shipments SET load_weight_kg = 40000 WHERE shipment_id = :s"), {"s": board.p})
    prop = board.propose()
    assert not prop.candidates
    assert {x.excluded_reason for x in prop.excluded} == {"PRIORITY_RUN_NOT_FEASIBLE"}


def test_priority_run_may_be_longer_than_the_moved_run_if_the_next_slot_is_free(make_world, cap_engine, clock, settings):
    b = Board(make_world, cap_engine, clock, settings, slot_minutes=30, hours=range(8, 14), n_unload=20, p_unload=45)
    # N1 09:00, N2 10:00, N3 11:00 on 30-minute slots; each leaves the following half hour free
    prop = b.propose()
    assert len(prop.candidates) == 3 and all(c.priority_slot_count == 2 for c in prop.candidates)
    # take 09:30 and the next candidate-run slot: N1 can no longer be displaced by a two-slot load
    (x,) = b.w.shipments(1, unload_min=20)
    assert cap.book_initial(cap_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=x,
                            start_slot_id=b.w.slot(0, 9, 30)).outcome == R.CONFIRMED
    prop = b.propose()
    by = {x.shipment_id: x for x in prop.excluded}
    assert by[b.sid["N1"]].excluded_reason == "PRIORITY_RUN_NOT_FREE"
    assert b.sid["N1"] not in [c.shipment_id for c in prop.candidates]


def test_priority_run_shorter_than_the_moved_run(make_world, cap_engine, clock, settings):
    b = Board(make_world, cap_engine, clock, settings, slot_minutes=30, hours=range(8, 14), n_unload=45, p_unload=20)
    prop = b.propose()
    assert len(prop.candidates) == 3 and all(c.priority_slot_count == 1 for c in prop.candidates)
    assert all(len(c.slot_ids) == 2 and c.alternative.slot_count == 2 for c in prop.candidates)


def test_the_load_itself_must_be_a_priority_load(board):
    set_priority(board.w, board.p, "NORMAL")
    prop = board.propose()
    assert prop.outcome == R.NOT_ELIGIBLE and prop.reasons == ("P_NOT_PRIORITY_LOAD",) and not prop.candidates
    set_priority(board.w, board.p, "CRITICAL")
    default_priority(board.w, board.p)
    assert board.propose().reasons == ("P_PRIORITY_DEFAULTED",)
    board.w.invalidate(board.p)
    assert board.propose().outcome == R.ORDER_NOT_BOOKABLE


# ---------------------------------------------------------------------------------------------- read-only + agrees with the write

def test_proposal_is_read_only(board):
    tables = ("capacity_claims", "appointments", "audit_log", "outbox", "idempotency_keys")
    before = {t: board.w.count(t) for t in tables}
    board.propose()
    assert {t: board.w.count(t) for t in tables} == before


@pytest.mark.parametrize("name,needs_reason", [("N1", False), ("N3", True)])
def test_every_proposed_candidate_is_accepted_by_the_write(board, name, needs_reason):
    if needs_reason:
        gate_in(board.w, board.sid[name])
    cand = next(c for c in board.propose().candidates if board.names([c])[0] == name)
    assert cand.needs_reason is needs_reason
    r = cap.priority_reschedule(
        board.e, board.c, board.s, actor=OPS_ACTOR, idempotency_key=key(), priority_shipment_id=board.p,
        moved_claim_id=cand.claim_id, alternative_slot_id=cand.alternative.start_slot_id,
        reason="Urgent" if needs_reason else None)
    assert r.outcome == R.RESCHEDULED
    assert r.slot_ids == cand.priority_slot_ids
    assert r.detail["moved_slot_ids"] == list(cand.alternative.slot_ids)


# ---------------------------------------------------------------------------------------------- facility schedule

def test_facility_schedule_sequences_each_dock_and_writes_nothing(make_world, cap_engine, clock, settings):
    ctx = Ctx(make_world(docks=2, hours=range(8, 14)), cap_engine, clock, settings)
    w = ctx.w
    a, b, c = (w.shipments(1, eta_hour=h)[0] for h in (5.5, 5.5, 5.0))
    for sid, hour in ((a, 9), (b, 10), (c, 11)):
        r = cap.book_initial(cap_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=sid,
                             start_slot_id=w.slot(0, hour))
        assert r.outcome == R.CONFIRMED
        if sid == a:
            cap.start_unloading(cap_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(), claim_id=r.claim_id)
    (unbooked,) = w.shipments(1)
    before = {t: w.count(t) for t in ("capacity_claims", "appointments", "audit_log", "outbox")}
    with cap_engine.connect() as conn:
        sched = facility_schedule(conn, w.facility_id, clock.now(), settings)
    assert {t: w.count(t) for t in before} == before  # advice only
    d1 = next(x for x in sched.docks if x.dock_code == "D1")
    order = [e.truck.shipment_id for e in d1.sequence]
    assert order == [a, c, b]  # unloading truck fixed first; then earliest ETA (C 05:00 before B 05:30)
    assert d1.sequence[0].truck.fixed and d1.sequence[0].truck.stage == "IN_DOCK"
    assert [e.position for e in d1.sequence] == [1, 2, 3]
    assert all({"fit_tier", "arrival", "priority_rank", "order"} <= set(e.score) for e in d1.sequence)
    assert [t.shipment_id for t in sched.unbooked] == [unbooked]
    assert len(sched.unbooked_options[unbooked]) == 3 and next(x for x in sched.docks if x.dock_code == "D2").sequence == ()


def test_fit_and_priority_order_trucks_with_the_same_eta(make_world, cap_engine, clock, settings):
    ctx = Ctx(make_world(docks=1, hours=range(8, 14)), cap_engine, clock, settings)
    w = ctx.w
    lo, hi, heavy = (w.shipments(1)[0] for _ in range(3))
    set_priority(w, lo, "LOW")
    set_priority(w, hi, "CRITICAL")
    for sid, hour in ((lo, 9), (hi, 10), (heavy, 11)):
        assert cap.book_initial(cap_engine, clock, settings, actor=OPS_ACTOR, idempotency_key=key(), shipment_id=sid,
                                start_slot_id=w.slot(0, hour)).outcome == R.CONFIRMED
    with w.engine.begin() as conn:  # now overweight for the dock: booked before the limit changed
        conn.execute(text("UPDATE shipments SET load_weight_kg = 40000 WHERE shipment_id = :s"), {"s": heavy})
    with cap_engine.connect() as conn:
        sched = facility_schedule(conn, w.facility_id, clock.now(), settings)
    seq = sched.docks[0].sequence
    assert [e.truck.shipment_id for e in seq] == [hi, lo, heavy]  # same ETA: priority desc; unfit last
    assert [e.truck.fit_tier for e in seq] == [0, 0, 3] and "OVERWEIGHT_FOR_DOCK" in seq[2].truck.fit_reasons


def test_seeded_facility_schedule_keeps_the_unloading_truck_fixed(cap_engine, settings):
    with cap_engine.connect() as conn:
        sched = facility_schedule(conn, "FAC-JAI-01", SEED_CLOCK_START, settings)
        d2 = next(d for d in sched.docks if d.dock_code == "D2")
        assert d2.sequence[0].truck.shipment_id == "SHP1002" and d2.sequence[0].truck.fixed
        assert d2.sequence[0].truck.stage == "IN_DOCK"
        stages = {t.shipment_id: t.stage for d in sched.docks for e in d.sequence for t in [e.truck]}
        assert stages["SHP1003"] == "YARD_EARLY" and stages["SHP1007"] == "IN_TRANSIT"
        assert sched.blocked_slots is not None


def test_seeded_proposal_for_shp1009_is_read_only_and_explains_every_booking(cap_engine, settings):
    tables = ("capacity_claims", "appointments", "audit_log", "outbox")
    with cap_engine.connect() as conn:
        before = {t: conn.execute(text(f"SELECT count(*) FROM {t}")).scalar_one() for t in tables}
        prop = propose_priority_moves(conn, "SHP1009", "FAC-JAI-01", SEED_CLOCK_START, settings)
        after = {t: conn.execute(text(f"SELECT count(*) FROM {t}")).scalar_one() for t in tables}
    assert before == after
    assert prop.outcome == R.OK
    seen = {c.shipment_id for c in prop.candidates} | {x.shipment_id for x in prop.excluded}
    assert "SHP1009" not in seen and {"SHP1002", "SHP1017"} <= seen
    unloading = next(x for x in prop.excluded if x.shipment_id == "SHP1002")
    assert unloading.excluded_reason == "UNLOADING" and unloading.status == "IN_PROGRESS"
    assert all(x.excluded_reason for x in prop.excluded) and all(c.alternative for c in prop.candidates)
    # SHP1009 is already confirmed at 11:00 IST: a booking that is not earlier would not improve it
    not_better = next(x for x in prop.excluded if x.shipment_id == "SHP1017")
    assert not_better.excluded_reason == "PRIORITY_LOAD_NOT_IMPROVED"
    own_start = min(x.window_start for x in prop.excluded if x.shipment_id == "SHP1017")  # same day, later slot
    assert all(c.window_start < own_start for c in prop.candidates)
    ranks = [c.score["n_priority_rank"] for c in prop.candidates]
    assert ranks == sorted(ranks)  # lower priority first
