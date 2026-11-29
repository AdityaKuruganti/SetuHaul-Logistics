"""Option ranking (B6). Pure `rank_options` / `rank_pairs` plus a read-only helper that gathers the inputs.

Sort key, in this order (every part is in the option's `score` dict so ops and the agent can explain it):
1. fit tier: 0 = no warnings, 1 = has warnings (B3 warnings, an overlap into the next booking on the dock, ...),
   2 = needs manual approval (after the last new start);
2. weighted score, smaller first: wait_slots * w_wait + dock misuse penalty + idle_slots * w_idle, where
   wait_slots = slots between the earliest candidate start and this start, the misuse penalty applies to a load that
   does not need refrigeration on a refrigerated / REEFER dock (reefer_misuse) or does not need HEAVY on a HEAVY dock
   (heavy_misuse) so scarce docks stay free, and idle_slots = the idle tail (minutes of the run beyond unload +
   turnover buffer) in slots. Weights are Settings (`rank_*`); idle is small by default so it separates otherwise equal
   options but does not beat an earlier start;
3. earliest start; 4. priority, higher first (only meaningful when ranking (shipment, window) pairs facility-wide);
5. dock code, shipment id, facility id (deterministic).

Overlap penalty (carry-forward from B3): under `unload_fit_mode = START_WINDOW` an unload may run past the end of
its run into the next active booking on the same dock. `overlap_min` is how far the unload would reach into that
booking; it adds the warning `OVERLAPS_NEXT_BOOKING` (tier 1). Under WITHIN_SLOT the unload always fits its run,
so the overlap is zero by construction.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Mapping, Sequence

from sqlalchemy import Connection, text

from setuhaul.capacity.queries import evaluate_runs, free_slot_ids
from setuhaul.capacity.reschedule import priority_rank
from setuhaul.capacity.results import WindowOption
from setuhaul.capacity.states import ACTIVE_CLAIM_STATUSES
from setuhaul.config import Settings
from setuhaul.eta.service import estimate_eta
from setuhaul.feasibility.engine import build_run, lookahead_min
from setuhaul.capacity.queries import driver_slot_counts, run_breaks_driver_cap
from setuhaul.feasibility.facts import DockFacts, FactsBundle, ShipmentFacts, SlotFacts, load_facts, load_slots
from setuhaul.tracing import start_span

OVERLAP_WARNING = "OVERLAPS_NEXT_BOOKING"
_ACTIVE = ",".join(f"'{s}'" for s in ACTIVE_CLAIM_STATUSES)


@dataclass(frozen=True)
class RankedOption:
    shipment_id: str
    window: WindowOption
    fit_tier: int
    warnings: tuple[str, ...]
    idle_tail_min: int
    overlap_min: int
    priority_rank: int
    score: dict = field(default_factory=dict)  # transparent components, JSON friendly


def _tier(window: WindowOption, extra_warnings: Sequence[str]) -> int:
    if window.needs_manual_approval:
        return 2
    return 1 if (window.warnings or extra_warnings) else 0


def _idle_tail(window: WindowOption, shipment: ShipmentFacts, settings: Settings) -> int:
    run_min = int((window.window_end - window.window_start).total_seconds() / 60)
    need = shipment.expected_unload_min
    if need is None:
        return 0
    return max(0, run_min - (need + settings.dock_turnover_buffer_min))


def _misuse(shipment: ShipmentFacts, dock: DockFacts | None, settings: Settings) -> tuple[float, float]:
    """(reefer_misuse, heavy_misuse) penalties: a scarce dock given to a load that does not need it."""
    if dock is None:
        return 0.0, 0.0
    reefer = (not shipment.temperature_control_required) and (dock.supports_refrigerated or dock.dock_type == "REEFER")
    heavy = shipment.required_dock_type != "HEAVY" and dock.dock_type == "HEAVY"
    return (settings.rank_reefer_misuse_penalty if reefer else 0.0,
            settings.rank_heavy_misuse_penalty if heavy else 0.0)


def rank_pairs(
    pairs: Sequence[tuple[ShipmentFacts, WindowOption]], settings: Settings, *,
    overlap_min: Mapping[tuple, int] | None = None, limit: int | None = None,
    docks: Mapping[str, DockFacts] | None = None,
) -> list[RankedOption]:
    """Rank (shipment, window) pairs. `overlap_min[(shipment_id, facility_id, window_start)]` (or with the window's
    dock_id appended) = minutes the unload would reach into the next active booking on the dock (default 0).
    `docks` (dock_id -> facts) enables the scarce-dock penalties for windows that carry a `dock_id`.
    Deterministic; trimmed to `limit`."""
    overlap_min = overlap_min or {}
    docks = docks or {}
    earliest = min((w.window_start for _, w in pairs), default=None)
    rows = []
    for shipment, window in pairs:
        key = (shipment.shipment_id, window.facility_id, window.window_start)
        over = overlap_min.get(key + (window.dock_id,), overlap_min.get(key, 0))
        extra = (OVERLAP_WARNING,) if over > 0 else ()
        tier = _tier(window, extra)
        idle = _idle_tail(window, shipment, settings)
        prank = priority_rank(shipment.priority_code)
        warnings = tuple(window.warnings) + extra
        slot_min = max(1.0, (window.window_end - window.window_start).total_seconds() / 60 / max(1, window.slot_count))
        wait_slots = (window.window_start - earliest).total_seconds() / 60 / slot_min
        idle_slots = idle / slot_min
        dock = docks.get(window.dock_id) if window.dock_id else None
        reefer_pen, heavy_pen = _misuse(shipment, dock, settings)
        wait_c, idle_c = wait_slots * settings.rank_w_wait, idle_slots * settings.rank_w_idle
        total = round(wait_c + reefer_pen + heavy_pen + idle_c, 6)
        opt = RankedOption(
            shipment_id=shipment.shipment_id, window=window, fit_tier=tier, warnings=warnings, idle_tail_min=idle,
            overlap_min=over, priority_rank=prank,
            score={"fit_tier": tier, "warnings": list(warnings), "needs_manual_approval": window.needs_manual_approval,
                   "window_start": window.window_start.isoformat(), "priority_rank": prank,
                   "idle_tail_min": idle, "overlap_min": over, "slot_count": window.slot_count,
                   "wait_slots": round(wait_slots, 4), "idle_slots": round(idle_slots, 4),
                   "wait_cost": round(wait_c, 6), "idle_cost": round(idle_c, 6),
                   "reefer_misuse_penalty": reefer_pen, "heavy_misuse_penalty": heavy_pen, "total": total,
                   "dock_code": dock.dock_code if dock else None,
                   "order": ["fit_tier", "total", "window_start", "priority_rank desc", "dock_code"]})
        rows.append((opt, dock.dock_code if dock else ""))
    rows.sort(key=lambda t: (t[0].fit_tier, t[0].score["total"], t[0].window.window_start, -t[0].priority_rank,
                             t[1], t[0].shipment_id, t[0].window.facility_id))
    ranked = [o for o, _ in rows]
    return ranked[: limit if limit is not None else settings.max_options_shown]


def rank_options(
    windows: Sequence[WindowOption], shipment: ShipmentFacts, settings: Settings, *,
    overlap_min: Mapping[datetime, int] | None = None,
) -> list[RankedOption]:
    """Rank one shipment's windows (B4 `search_windows` output) and trim to `max_options_shown`.
    `overlap_min` maps window_start -> overlap minutes (see module docstring); omit for none."""
    mapped = {(shipment.shipment_id, w.facility_id, start): v
              for w in windows for start, v in (overlap_min or {}).items() if start == w.window_start}
    return rank_pairs([(shipment, w) for w in windows], settings, overlap_min=mapped)


# ---------------------------------------------------------------------------------------------- read-only inputs

def free_feasible_runs(
    conn: Connection, bundle: FactsBundle, eta, now: datetime, settings: Settings, *, after: datetime,
    before: datetime | None = None, exclude_slots: frozenset[str] = frozenset(), all_docks: bool = False,
    apply_driver_cap: bool = False,
) -> list[tuple[tuple[SlotFacts, ...], object]]:
    """For every base-slot start in [after, before): the first (dock-code order) run that is free and feasible for
    this shipment, with its B3 result; with `all_docks=True` every free feasible run (one per dock) instead. Same
    logic as `search_windows`, but keeps the slot rows (dock, ids). `exclude_slots` are treated as not free (e.g. the
    run a priority load is about to take). `apply_driver_cap` drops runs that would put the driver over
    `driver_daily_slot_cap` on a local day (the shipment's own booking is not counted). Reads only."""
    before = before or after + timedelta(minutes=settings.search_horizon_min)
    slots = load_slots(conn, bundle.facility.facility_id, after,
                       before + timedelta(minutes=lookahead_min(bundle.shipment, settings)))
    free = set(free_slot_ids(conn, [s.slot_id for s in slots])) - set(exclude_slots)
    by_dock: dict[str, dict[datetime, SlotFacts]] = {}
    for sl in slots:
        by_dock.setdefault(sl.dock_id, {})[sl.slot_start_ts] = sl
    code = {d_id: d.dock_code for d_id, d in bundle.docks.items()}
    counts = None
    if apply_driver_cap and settings.driver_daily_slot_cap and settings.driver_daily_slot_cap > 0:
        counts = driver_slot_counts(conn, bundle.shipment.driver_id, bundle.facility.timezone,
                                    exclude_shipment_id=bundle.shipment.shipment_id)
    out = []
    for start in sorted({sl.slot_start_ts for sl in slots if after <= sl.slot_start_ts < before}):
        runs = [r for r in (build_run(m, start, bundle.shipment, settings) for m in by_dock.values()) if r]
        runs.sort(key=lambda r: (code.get(r[0].dock_id, ""), r[0].slot_id))
        ok = [(run, res) for run, res in evaluate_runs(bundle, [r for r in runs if all(x.slot_id in free for x in r)],
                                                       eta, now, settings) if res.feasible]
        if counts is not None:
            ok = [(run, res) for run, res in ok
                  if not run_breaks_driver_cap([x.slot_start_ts for x in run], counts, bundle.facility.timezone, settings)]
        out.extend(ok if all_docks else ok[:1])
    return out


def overlap_into_next(conn: Connection, run: Sequence[SlotFacts], shipment: ShipmentFacts, settings: Settings) -> int:
    """Minutes the unload (start + expected_unload_min) reaches past the run end into the NEXT active booking on
    the same dock; 0 when it fits the run or the next booking starts after the unload. Reads only."""
    if shipment.expected_unload_min is None:
        return 0
    unload_end = run[0].slot_start_ts + timedelta(minutes=shipment.expected_unload_min)
    if unload_end <= run[-1].slot_end_ts:
        return 0
    nxt = conn.execute(
        text(f"""SELECT min(c.window_start) FROM capacity_claims c JOIN appointment_slots s ON s.slot_id = c.slot_id
                 WHERE s.dock_id = :d AND c.status IN ({_ACTIVE}) AND c.window_start >= :e"""),
        {"d": run[0].dock_id, "e": run[-1].slot_end_ts}).scalar_one_or_none()
    if nxt is None or nxt >= unload_end:
        return 0
    return int((unload_end - nxt).total_seconds() / 60)


def ranked_options_for_shipment(
    conn: Connection, shipment_id: str, now: datetime, settings: Settings, *, after: datetime | None = None,
    before: datetime | None = None,
) -> list[RankedOption]:
    """The up-to-`max_options_shown` best windows for one shipment, read-only (reserves nothing)."""
    with start_span("scheduling.rank_options", shipment_id=shipment_id) as span:
        bundle = load_facts(conn, shipment_id)
        eta = estimate_eta(bundle.shipment, bundle.eta_updates, now, settings)
        found = free_feasible_runs(conn, bundle, eta, now, settings, after=after or now, before=before,
                                   all_docks=True, apply_driver_cap=True)
        windows, over = [], {}
        for run, res in found:
            w = WindowOption(
                facility_id=bundle.facility.facility_id, window_start=run[0].slot_start_ts,
                window_end=run[-1].slot_end_ts, free_slots=1, warnings=tuple(res.warnings),
                needs_manual_approval=res.needs_manual_approval, slot_count=len(run), dock_id=run[0].dock_id)
            windows.append(w)
            over[(shipment_id, w.facility_id, w.window_start, w.dock_id)] = overlap_into_next(conn, run, bundle.shipment, settings)
        ranked = rank_pairs([(bundle.shipment, w) for w in windows], settings, overlap_min=over, docks=bundle.docks)
        span.set_attribute("options", len(ranked))
        return ranked
