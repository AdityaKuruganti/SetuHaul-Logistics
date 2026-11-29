"""propose_priority_moves (B6): which bookings could give a HIGH / CRITICAL load a slot. Read-only advice for
ops; the one write is `capacity.priority_reschedule`, which re-checks every rule under lock.

For P (the priority load) and each CONFIRMED / IN_PROGRESS booking N at the facility the 9b rules decide:
* excluded (with `excluded_reason`, plus every other reason in `excluded_reasons`): N's priority is defaulted,
  N is unloading, N is not strictly lower priority than P, P cannot use N's run (no run of P's length starting at
  N's start on N's dock once N's whole run is freed / not feasible for P's ETA / a needed slot is taken), N has no
  free feasible alternative run for its own load at the same facility, or N was already moved
  `max_moves_per_booking_per_day` times today;
* `needs_reason`: N's truck is at the gate / in the yard, or the slot starts in under `reschedule_notice_min`.

Ranking of the eligible ones (all parts are in `score`): lower priority first, no written reason needed first,
smaller delay for N (its alternative start minus its current start), later N ETA first (it has the most slack).
Nothing here reserves or changes anything; `free_window_available` is reported only as context (P may still want
an earlier slot than the free ones).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import Connection, text

from setuhaul.capacity import reschedule as RS
from setuhaul.capacity import results as R
from setuhaul.capacity import service as S
from setuhaul.capacity.queries import evaluate_runs, free_slot_ids, order_gate
from setuhaul.config import Settings
from setuhaul.eta.service import estimate_eta
from setuhaul.feasibility.facts import load_facts, load_slot
from setuhaul.scheduling.ranking import free_feasible_runs
from setuhaul.tracing import start_span


@dataclass(frozen=True)
class AlternativeSlot:
    start_slot_id: str
    slot_ids: tuple[str, ...]
    window_start: datetime
    window_end: datetime
    dock_id: str
    dock_code: str
    slot_count: int


@dataclass(frozen=True)
class MoveCandidate:
    claim_id: str  # N's booking (primary claim id)
    shipment_id: str
    priority_code: str
    status: str
    dock_code: str
    window_start: datetime
    window_end: datetime
    slot_ids: tuple[str, ...]
    needs_reason: bool
    reason_codes: tuple[str, ...]  # why a written reason is needed (AT_GATE / UNDER_NOTICE)
    excluded_reason: str | None  # headline exclusion; None = eligible candidate
    excluded_reasons: tuple[str, ...]
    alternative: AlternativeSlot | None  # N's earliest free feasible run (the proposed alternative)
    priority_slot_ids: tuple[str, ...]  # the run P would get
    priority_slot_count: int
    delay_min: float | None
    n_eta: datetime | None
    score: dict = field(default_factory=dict)


@dataclass(frozen=True)
class MoveProposal:
    outcome: str  # R.OK | R.ORDER_NOT_BOOKABLE | R.NOT_ELIGIBLE (P itself may not displace anyone; see reasons)
    priority_shipment_id: str
    facility_id: str
    reasons: tuple[str, ...] = ()
    free_window_available: bool = False
    first_free_window_start: datetime | None = None
    candidates: tuple[MoveCandidate, ...] = ()  # eligible, best first
    excluded: tuple[MoveCandidate, ...] = ()  # with excluded_reason


def propose_priority_moves(conn: Connection, priority_shipment_id: str, facility_id: str, now: datetime,
                           settings: Settings) -> MoveProposal:
    with start_span("scheduling.propose_priority_moves", shipment_id=priority_shipment_id) as span:
        proposal = _propose(conn, priority_shipment_id, facility_id, now, settings)
        span.set_attribute("outcome", proposal.outcome)
        span.set_attribute("candidates", len(proposal.candidates))
        span.set_attribute("excluded", len(proposal.excluded))
        return proposal


def _propose(conn, p_id, facility_id, now, settings) -> MoveProposal:
    p_ship, gate = order_gate(conn, p_id, lock=False)
    if gate:
        return MoveProposal(R.ORDER_NOT_BOOKABLE, p_id, facility_id, tuple(gate))
    if p_ship["destination_facility_id"] != facility_id:
        return MoveProposal(R.NOT_ELIGIBLE, p_id, facility_id, (RS.DIFFERENT_FACILITY,))
    p_bundle = load_facts(conn, p_id)
    p_eta = estimate_eta(p_bundle.shipment, p_bundle.eta_updates, now, settings)
    p_defaulted = RS.priority_defaulted(conn, p_id)
    problems = []
    if RS.priority_rank(p_ship["priority_code"]) < RS.priority_rank(settings.priority_reschedule_min_priority):
        problems.append("P_NOT_PRIORITY_LOAD")
    if p_defaulted:
        problems.append("P_PRIORITY_DEFAULTED")
    if problems:
        return MoveProposal(R.NOT_ELIGIBLE, p_id, facility_id, tuple(problems))

    free = free_feasible_runs(conn, p_bundle, p_eta, now, settings, after=now)
    p_own = {r["slot_id"] for r in conn.execute(
        text("SELECT slot_id FROM capacity_claims WHERE shipment_id = :s AND status IN "
             "('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')"), {"s": p_id}).mappings().all()}
    refs = conn.execute(
        text("SELECT booking_ref::text FROM capacity_claims WHERE facility_id = :f AND run_index = 0 "
             "AND shipment_id <> :p AND status IN ('CONFIRMED','IN_PROGRESS')"), {"f": facility_id, "p": p_id}
    ).scalars().all()
    p_confirmed_start = conn.execute(
        text("SELECT min(window_start) FROM capacity_claims WHERE shipment_id = :s AND status = 'CONFIRMED' "
             "AND run_index = 0"), {"s": p_id}).scalar_one()
    eligible: list[MoveCandidate] = []
    excluded: list[MoveCandidate] = []
    for ref in refs:
        booking = S._load_booking(conn, ref)
        if booking["status"] != "IN_PROGRESS" and booking["window_end"] <= now:
            continue  # the slot is over
        cand = _evaluate(conn, p_id, p_bundle, p_eta, p_own, p_confirmed_start, booking, now, settings)
        (excluded if cand.excluded_reason else eligible).append(cand)
    eligible.sort(key=lambda c: (c.score["n_priority_rank"], c.needs_reason, c.delay_min, -c.n_eta.timestamp(),
                                 c.claim_id))
    excluded.sort(key=lambda c: (c.window_start, c.claim_id))
    return MoveProposal(R.OK, p_id, facility_id, free_window_available=bool(free),
                        first_free_window_start=free[0][0][0].slot_start_ts if free else None,
                        candidates=tuple(eligible), excluded=tuple(excluded))


def _evaluate(conn, p_id, p_bundle, p_eta, p_own, p_confirmed_start, booking, now, settings) -> MoveCandidate:
    n_id = booking["shipment_id"]
    facts = RS.gather_move_facts(conn, settings, p_id, booking, now)
    reasons = list(RS.exclusion_reasons(facts, settings))
    if RS.not_improved(p_confirmed_start, booking["window_start"]):
        reasons.append(RS.PRIORITY_LOAD_NOT_IMPROVED)
    needs = RS.needs_reason_codes(facts, settings)
    n_slots = list(booking["slot_ids"])
    p_ids: tuple[str, ...] = ()
    alt: AlternativeSlot | None = None
    delay = None
    n_bundle = load_facts(conn, n_id)
    n_eta = estimate_eta(n_bundle.shipment, n_bundle.eta_updates, now, settings)

    # can P use N's run once N's whole run is freed?
    n_start = load_slot(conn, n_slots[0])
    p_run = RS._run_on_dock(conn, booking["facility_id"], n_start, p_bundle.shipment, settings)
    if p_run is None:
        reasons.append(RS.PRIORITY_RUN_UNAVAILABLE)
    else:
        p_ids = tuple(x.slot_id for x in p_run)
        (_, res), = evaluate_runs(p_bundle, [p_run], p_eta, now, settings)
        if not res.feasible:
            reasons.append(RS.PRIORITY_RUN_NOT_FEASIBLE)
        tail = [s for s in p_ids if s not in set(n_slots) and s not in p_own]
        if len(free_slot_ids(conn, tail)) != len(tail):
            reasons.append(RS.PRIORITY_RUN_NOT_FREE)

    # does N have a free feasible alternative (only searched when nothing else excludes it)?
    if not reasons:
        found = free_feasible_runs(conn, n_bundle, n_eta, now, settings, after=now,
                                   exclude_slots=frozenset(p_ids) | frozenset(n_slots))
        if found:
            run = found[0][0]
            code = n_bundle.docks[run[0].dock_id].dock_code
            alt = AlternativeSlot(run[0].slot_id, tuple(x.slot_id for x in run), run[0].slot_start_ts,
                                  run[-1].slot_end_ts, run[0].dock_id, code, len(run))
            delay = (alt.window_start - booking["window_start"]).total_seconds() / 60
        else:
            reasons.append(RS.NO_ALTERNATIVE)
    reasons = list(RS.order_exclusions(reasons))
    n_rank = RS.priority_rank(facts.n_priority)
    return MoveCandidate(
        claim_id=booking["claim_id"], shipment_id=n_id, priority_code=facts.n_priority, status=booking["status"],
        dock_code=booking["dock_code"], window_start=booking["window_start"], window_end=booking["window_end"],
        slot_ids=tuple(n_slots), needs_reason=bool(needs), reason_codes=needs,
        excluded_reason=reasons[0] if reasons else None, excluded_reasons=tuple(reasons), alternative=alt,
        priority_slot_ids=p_ids, priority_slot_count=len(p_ids), delay_min=delay, n_eta=n_eta.point,
        score={"n_priority_rank": n_rank, "needs_reason": bool(needs), "delay_min": delay,
               "n_eta": n_eta.point.isoformat(), "moves_today": facts.moves_today,
               "order": ["n_priority_rank asc", "needs_reason false first", "delay_min asc", "n_eta later first"]})
