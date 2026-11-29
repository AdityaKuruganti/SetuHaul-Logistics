"""Sweeper runner: every job, each item in its own transaction and its own ROOT span.

Tracing (user priority): each item runs as a root span `sweeper.<job>` with attributes kind=sweeper, job,
shipment_id (when known) and outcome. Capacity / escalation spans opened inside nest below it. Attributes never
carry message text or personal data.

An item that fails is recorded in the report and the sweep goes on: one bad row must never stop hold expiry.
Hold expiry runs first because an unexpired-but-unswept HELD claim keeps its slot blocked.
"""
from __future__ import annotations

import itertools
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Iterator, Sequence

from sqlalchemy import Engine

from setuhaul.clock import Clock, SystemClock
from setuhaul.config import Settings, get_settings
from setuhaul.tracing import start_root_span

NO_ACTION = frozenset({"NOOP", "SKIPPED"})


@dataclass
class SweepReport:
    """`actions` counts effective actions as "<job>.<OUTCOME>" (e.g. "hold_expiry.EXPIRED"); items that found
    nothing to do or were taken by another sweeper are not counted. `events` keeps (job, outcome, shipment_id)."""
    events: list[tuple[str, str, str | None]] = field(default_factory=list)
    errors: list[tuple[str, str | None, str]] = field(default_factory=list)  # (job, shipment_id, error type)
    skipped: int = 0
    truncated: list[str] = field(default_factory=list)  # jobs that hit sweeper_batch_limit: the rest waits

    def add(self, job: str, outcome: str, shipment_id: str | None = None) -> None:
        if outcome == "SKIPPED":
            self.skipped += 1
        elif outcome not in NO_ACTION:
            self.events.append((job, outcome, shipment_id))

    @property
    def actions(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for job, outcome, _ in self.events:
            out[f"{job}.{outcome}"] = out.get(f"{job}.{outcome}", 0) + 1
        return out

    def get(self, key: str) -> int:
        return self.actions.get(key, 0)

    @property
    def total(self) -> int:
        return len(self.events)

    def for_shipments(self, prefix: str) -> "SweepReport":
        """The part of the report about shipments whose id starts with `prefix` (tests that share a database)."""
        return SweepReport([e for e in self.events if (e[2] or "").startswith(prefix)],
                           [e for e in self.errors if (e[1] or "").startswith(prefix)], 0, list(self.truncated))


def cap_rows(rows: list, limit: int, report: SweepReport, job: str) -> list:
    """Queries fetch `limit + 1` rows; more than `limit` means the job was cut short (reported, never silent)."""
    if len(rows) > limit:
        report.truncated.append(job)
        return rows[:limit]
    return rows


@contextmanager
def root_span(name: str, shipment_id: str | None, **attrs) -> Iterator:
    """A ROOT span (new trace, request id, traceparent) even when called inside another span (sweeper items are roots)."""
    kind = attrs.pop("kind", "sweeper")
    with start_root_span(name, kind=kind, shipment_id=shipment_id, **attrs) as span:
        yield span


def run_item(report: SweepReport, job: str, shipment_id: str | None, fn: Callable[[], str | Sequence[str] | None],
             **attrs) -> None:
    """Run one item. `fn` does its own transaction and returns an outcome string (or several)."""
    with root_span(f"sweeper.{job}", shipment_id, kind="sweeper", job=job, **attrs) as span:
        try:
            outcome = fn() or "NOOP"
        except Exception as exc:  # noqa: BLE001 - the sweep must go on; the error type is recorded, never text
            span.set_attribute("outcome", "ERROR")
            span.set_attribute("error_type", type(exc).__name__)
            report.errors.append((job, shipment_id, type(exc).__name__))
            return
        outcomes = [outcome] if isinstance(outcome, str) else list(outcome)
        span.set_attribute("outcome", ",".join(outcomes))
        for o in outcomes:
            report.add(job, o, shipment_id)


def outbox_relay(engine: Engine, clock: Clock, settings: Settings, report: SweepReport) -> None:
    """B11: one relay pass inside the sweep. Parallel relays are safe (row locks + the notifications unique key)."""
    from setuhaul.notify.relay import relay_once
    from setuhaul.portal.tracking import register as register_tracking_ids

    register_tracking_ids()  # B13: consignee messages carry a tracking id (idempotent; the CLI relay does the same)
    r = relay_once(engine, clock, settings)
    for _ in range(r.dead):
        report.add("outbox_relay", "DEAD")
    for _ in range(r.delivered):
        report.add("outbox_relay", "DELIVERED")
    for _ in range(r.retried):
        report.add("outbox_relay", "RETRY")
    for err in r.errors:
        report.errors.append(("outbox_relay", None, err))


JobFn = Callable[[Engine, Clock, Settings, SweepReport], None]


def registry() -> dict[str, JobFn]:
    """Ordered job registry (dict order = run order)."""
    from setuhaul.costs.budget import budget_alerts
    from setuhaul.sweeper import alerts, jobs, waitlist_jobs
    from setuhaul.traces.jobs import trace_retention

    return {
        "hold_expiry": jobs.hold_expiry,  # capacity-critical: always first
        "waitlist_offer_expiry": waitlist_jobs.offer_expiry,
        "waitlist_cleanup": waitlist_jobs.cleanup,
        "overdue_request": jobs.overdue_request,
        "cancel_prompt_expiry": jobs.cancel_prompt_expiry,
        "no_show": jobs.no_show,
        "process_waitlists": waitlist_jobs.process_waitlists,  # after everything that frees slots
        "pickup_overdue": alerts.pickup_overdue,
        "not_at_gate": alerts.not_at_gate,
        "yard_and_unload": alerts.yard_and_unload,
        "gate_out_missing": alerts.gate_out_missing,
        "driver_reports": alerts.driver_reports,
        "booking_unfit": alerts.booking_unfit,
        "budget_alerts": budget_alerts,  # B14a: daily LLM spend / order cost over the configured budget
        "trace_retention": trace_retention,  # B14a: prune old spans and usage events
        "outbox_relay": outbox_relay,  # B11: deliver the notifications (a separate `relay` process may do it instead)
    }


_sweep_numbers = itertools.count()
_sweep_lock = threading.Lock()


def run_once(engine: Engine, clock: Clock, settings: Settings | None = None, *,
             jobs: Sequence[str] | None = None) -> SweepReport:
    """One sweep. `jobs` restricts it to named jobs (tests, ops tooling); default is every job. The slow
    BOOKING_UNFIT job runs on its own cadence (every `booking_unfit_every_n_sweeps`-th sweep of this process,
    starting with the first) unless it is named explicitly."""
    settings = settings or get_settings()
    report = SweepReport()
    with _sweep_lock:
        sweep_no = next(_sweep_numbers)
    for name, fn in registry().items():
        if jobs is not None and name not in jobs:
            continue
        if name == "booking_unfit" and jobs is None and sweep_no % max(1, settings.booking_unfit_every_n_sweeps):
            continue
        with root_span("sweeper.job", None, kind="sweeper", job=name) as span:
            try:
                fn(engine, clock, settings, report)
            except Exception as exc:  # noqa: BLE001
                span.set_attribute("outcome", "ERROR")
                span.set_attribute("error_type", type(exc).__name__)
                report.errors.append((name, None, type(exc).__name__))
    return report


HEARTBEAT_FILE = os.path.join(tempfile.gettempdir(), "setuhaul-sweeper.heartbeat")


def touch_heartbeat(path: str | None = None) -> None:
    """Container health signal: the file's mtime is the end of the last finished sweep (a failure here never stops the sweeper)."""
    try:
        with open(path or HEARTBEAT_FILE, "w") as fh:
            fh.write(str(time.time()))
    except OSError:
        pass


def run_forever(engine: Engine, settings: Settings | None = None, interval_s: float | None = None,
                clock: Clock | None = None, max_sweeps: int | None = None) -> int:
    """Loop `run_once` with the system clock. Returns the number of sweeps (only bounded by `max_sweeps`)."""
    settings = settings or get_settings()
    clock = clock or SystemClock()
    interval = settings.sweeper_interval_s if interval_s is None else interval_s
    sweeps = 0
    while max_sweeps is None or sweeps < max_sweeps:
        run_once(engine, clock, settings)
        sweeps += 1
        touch_heartbeat()
        if max_sweeps is not None and sweeps >= max_sweeps:
            break
        time.sleep(interval)
    return sweeps
