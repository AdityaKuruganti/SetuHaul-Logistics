"""Read-only capacity queries. No locks, no writes.

"Free" means: slot_status OPEN and no active claim (HELD / REQUESTED / CONFIRMED / IN_PROGRESS). Availability
is NEVER read from v_slot_availability (it only looks at appointments, so a HELD slot would show as free).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Sequence

from sqlalchemy import Connection, Engine, text

from setuhaul.clock import Clock
from setuhaul.config import Settings, get_settings
from setuhaul.eta.service import EtaEstimate, estimate_eta
from setuhaul.feasibility.engine import FeasibilityResult, build_run, check_run, find_runs, lookahead_min
from setuhaul.feasibility.facts import FactsBundle, SlotFacts, load_facts, load_slots
from setuhaul.capacity import results as R
from setuhaul.capacity.states import ACTIVE_CLAIM_STATUSES

_ACTIVE = ",".join(f"'{s}'" for s in ACTIVE_CLAIM_STATUSES)
ACTIVE_APPOINTMENTS = "('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')"

# Shipment states that can never be booked (the order checks decide everything else).
UNBOOKABLE_SHIPMENT_STATUSES = ("CANCELLED", "COMPLETED")


def order_gate(conn: Connection, shipment_id: str, *, lock: bool) -> tuple[dict | None, list[str]]:
    """Return (shipment row or None, refusal reasons). Reasons are empty when the order is bookable:
    shipment exists, not CANCELLED / COMPLETED, and its current order_checks row is VALID
    (PRIORITY_DEFAULTED is still VALID). With lock=True the shipment row is locked FOR UPDATE and the
    check row FOR SHARE, so a concurrent driver / truck change cannot slip in between check and claim."""
    row = conn.execute(
        text("SELECT shipment_id, current_status, destination_facility_id, driver_id, priority_code "
             "FROM shipments WHERE shipment_id = :s" + (" FOR UPDATE" if lock else "")),
        {"s": shipment_id},
    ).mappings().first()
    if row is None:
        return None, ["SHIPMENT_NOT_FOUND"]
    reasons: list[str] = []
    if row["current_status"] in UNBOOKABLE_SHIPMENT_STATUSES:
        reasons.append(f"SHIPMENT_{row['current_status']}")
    check = conn.execute(
        text("SELECT result, failures FROM order_checks WHERE shipment_id = :s AND is_current"
             + (" FOR SHARE" if lock else "")),
        {"s": shipment_id},
    ).mappings().first()
    if check is None:
        reasons.append("ORDER_CHECK_MISSING")
    elif check["result"] != "VALID":
        reasons.append("ORDER_INVALID")
        reasons += [f["code"] for f in check["failures"] or []]
    return dict(row), reasons


def driver_slot_counts(conn: Connection, driver_id: str | None, tz_name: str, *,
                       exclude_shipment_id: str | None = None) -> dict[date, int]:
    """Active claim rows (one per base slot) of this driver's shipments, per facility-local day. The shipment named in
    `exclude_shipment_id` is left out (its own booking is the one being replaced). Reads only."""
    if not driver_id:
        return {}
    rows = conn.execute(
        text(f"""SELECT (c.window_start AT TIME ZONE :tz)::date AS d, count(*) AS n
                 FROM capacity_claims c JOIN shipments sh ON sh.shipment_id = c.shipment_id
                 WHERE sh.driver_id = :drv AND c.status IN ({_ACTIVE})
                   AND (CAST(:ex AS text) IS NULL OR c.shipment_id <> CAST(:ex AS text))
                 GROUP BY 1"""),
        {"drv": driver_id, "tz": tz_name, "ex": exclude_shipment_id}).all()
    return {r[0]: int(r[1]) for r in rows}


def run_breaks_driver_cap(run_starts: Sequence[datetime], counts: dict[date, int], tz_name: str,
                          settings: Settings) -> bool:
    """True when adding a run (its slot start times) would push any local day over `driver_daily_slot_cap`."""
    cap = settings.driver_daily_slot_cap
    if not cap or cap <= 0:
        return False
    tz = ZoneInfo(tz_name)
    added: dict[date, int] = {}
    for st in run_starts:
        d = st.astimezone(tz).date()
        added[d] = added.get(d, 0) + 1
    return any(counts.get(d, 0) + n > cap for d, n in added.items())


def free_slot_ids(conn: Connection, slot_ids: Sequence[str], *, exclude_booking: str | None = None,
                  exclude_appointment: str | None = None) -> list[str]:
    """Slots that are OPEN with no active claim and no active appointment. `exclude_booking` / `exclude_appointment`
    ignore one booking's own rows (an ops move may shift a booking onto partly its own slots)."""
    if not slot_ids:
        return []
    rows = conn.execute(
        text(f"""SELECT s.slot_id FROM appointment_slots s
                 WHERE s.slot_id = ANY(:ids) AND s.slot_status = 'OPEN'
                   AND NOT EXISTS (SELECT 1 FROM capacity_claims c
                                   WHERE c.slot_id = s.slot_id AND c.status IN ({_ACTIVE})
                                     AND (CAST(:own_b AS uuid) IS NULL OR c.booking_ref <> CAST(:own_b AS uuid)))
                   AND NOT EXISTS (SELECT 1 FROM appointments a  -- an orphan active appointment blocks too
                                   WHERE a.slot_id = s.slot_id AND a.appointment_status IN {ACTIVE_APPOINTMENTS}
                                     AND (CAST(:own_a AS text) IS NULL OR a.appointment_id <> CAST(:own_a AS text)))"""),
        {"ids": list(slot_ids), "own_b": exclude_booking, "own_a": exclude_appointment},
    ).scalars().all()
    return list(rows)


def evaluate_runs(
    bundle: FactsBundle, runs: Sequence[Sequence[SlotFacts]], eta: EtaEstimate, now: datetime, settings: Settings,
) -> list[tuple[tuple[SlotFacts, ...], FeasibilityResult]]:
    """Feasibility of each run (unlocked pre-read), in the order given (find_runs gives dock-code order, which
    is the order a hold tries docks in)."""
    out = []
    for run in runs:
        run = tuple(run)
        dock = bundle.docks.get(run[0].dock_id)
        if dock is None:
            out.append((run, FeasibilityResult(False, False, ("DOCK_NOT_FOUND",), ())))
            continue
        out.append((run, check_run(
            shipment=bundle.shipment, vehicle=bundle.vehicle, facility=bundle.facility, rules=bundle.rules,
            dock=dock, slots=run, dock_events=bundle.dock_events, eta=eta, now=now, settings=settings)))
    return out


def load_run_slots(conn: Connection, bundle: FactsBundle, start: datetime, settings: Settings) -> tuple[SlotFacts, ...]:
    """The facility's slots from `start` far enough ahead to build any run starting there."""
    return load_slots(conn, bundle.facility.facility_id, start,
                      start + timedelta(minutes=lookahead_min(bundle.shipment, settings)))


def runs_at(conn: Connection, bundle: FactsBundle, start: datetime, settings: Settings):
    """Minimal runs (one per dock, dock-code order) starting exactly at `start`."""
    return find_runs(shipment=bundle.shipment, docks=bundle.docks, slots=load_run_slots(conn, bundle, start, settings),
                     start=start, settings=settings)


def search_windows_conn(
    conn: Connection, clock: Clock, shipment_id: str, after: datetime, before: datetime | None = None,
    settings: Settings | None = None,
) -> R.SearchResult:
    settings = settings or get_settings()
    now = clock.now()
    ship, reasons = order_gate(conn, shipment_id, lock=False)
    if reasons:
        return R.SearchResult(R.ORDER_NOT_BOOKABLE, shipment_id, reasons=tuple(reasons))
    bundle = load_facts(conn, shipment_id)
    eta = estimate_eta(bundle.shipment, bundle.eta_updates, now, settings)
    before = before or after + timedelta(minutes=settings.search_horizon_min)
    slots = load_slots(conn, bundle.facility.facility_id, after,
                       before + timedelta(minutes=lookahead_min(bundle.shipment, settings)))
    free = set(free_slot_ids(conn, [s.slot_id for s in slots]))
    by_dock: dict[str, dict[datetime, SlotFacts]] = {}
    for sl in slots:
        by_dock.setdefault(sl.dock_id, {})[sl.slot_start_ts] = sl
    code = {d_id: d.dock_code for d_id, d in bundle.docks.items()}
    starts = sorted({sl.slot_start_ts for sl in slots if after <= sl.slot_start_ts < before})
    options: list[R.WindowOption] = []
    for start in starts:
        runs = [r for r in (build_run(m, start, bundle.shipment, settings) for m in by_dock.values()) if r]
        runs.sort(key=lambda r: (code.get(r[0].dock_id, ""), r[0].slot_id))
        free_runs = [r for r in runs if all(x.slot_id in free for x in r)]
        ok = [(run, res) for run, res in evaluate_runs(bundle, free_runs, eta, now, settings) if res.feasible]
        if ok:
            run, res = ok[0]  # the run a hold would pin first
            options.append(R.WindowOption(
                facility_id=bundle.facility.facility_id, window_start=run[0].slot_start_ts,
                window_end=run[-1].slot_end_ts, free_slots=len(ok), warnings=tuple(res.warnings),
                needs_manual_approval=res.needs_manual_approval, slot_count=len(run)))
    return R.SearchResult(R.OK, shipment_id, tuple(options), eta_point=eta.point, eta_confidence=eta.confidence)


def search_windows(
    engine: Engine, clock: Clock, shipment_id: str, after: datetime, before: datetime | None = None,
    settings: Settings | None = None,
) -> R.SearchResult:
    """Run starts that have a free feasible run on some dock (one option per base-slot start), sorted by start;
    each option carries the run end and slot_count. Reads only: reserves nothing.
    B6 ranks and trims to max_options_shown."""
    from setuhaul.tracing import start_span

    with start_span("capacity.search_windows", shipment_id=shipment_id):
        with engine.connect() as conn:
            return search_windows_conn(conn, clock, shipment_id, after, before, settings)
