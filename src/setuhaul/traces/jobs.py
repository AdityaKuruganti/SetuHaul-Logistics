"""Sweeper job `trace_retention`: delete spans older than `trace_retention_days` and usage events older than
`usage_retention_months`. Runs on every `trace_retention_every_n_sweeps`-th sweep of the process (the first included)."""
from __future__ import annotations

import itertools

from sqlalchemy import Engine

from setuhaul import db
from setuhaul.clock import Clock
from setuhaul.config import Settings
from setuhaul.sweeper.runner import SweepReport, run_item
from setuhaul.traces.queries import prune_spans, prune_usage

_counter = itertools.count()


def trace_retention(engine: Engine, clock: Clock, settings: Settings, report: SweepReport, *, force: bool = False) -> None:
    if not force and next(_counter) % max(1, settings.trace_retention_every_n_sweeps):
        return

    def prune() -> str:
        with db.transaction(engine) as conn:
            spans = prune_spans(conn, clock.now(), settings)
            usage = prune_usage(conn, clock.now(), settings)
        return "PRUNED" if spans or usage else "NOOP"

    run_item(report, "trace_retention", None, prune)
