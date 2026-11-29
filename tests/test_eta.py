"""B3 ETA service tests on real seeded shipments."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from setuhaul.config import Settings
from setuhaul.eta.service import estimate_eta
from tests.feasibility_helpers import at, bundle

NOW = at("08:00")


def est(conn, sid, now=NOW, **shipment_changes):
    b = bundle(conn, sid)
    return estimate_eta(replace(b.shipment, **shipment_changes), b.eta_updates, now, Settings())


def test_two_updates_latest_wins(conn):
    e = est(conn, "SHP1006")  # ETA005 10:50 MEDIUM, then ETA006 11:20 HIGH
    assert (e.point, e.confidence, e.source) == (at("11:20"), "HIGH", "DRIVER_DECLARED")
    assert e.earliest == e.latest == at("11:20")  # HIGH: +-0


def test_low_confidence_range(conn):
    e = est(conn, "SHP1013")  # declared 11:00 LOW -> +-30
    assert e.confidence == "LOW" and e.point == at("11:00")
    assert (e.earliest, e.latest) == (at("10:30"), at("11:30"))


def test_medium_width_and_overrides(conn):
    b = bundle(conn, "SHP1006")
    first = min(b.eta_updates, key=lambda u: u.created_at)
    e = estimate_eta(b.shipment, (first,), NOW, Settings())
    assert e.confidence == "MEDIUM" and (e.earliest, e.latest) == (at("10:35"), at("11:05"))
    wide = Settings(eta_uncertainty_min_medium=20)
    assert estimate_eta(b.shipment, (first,), NOW, wide).latest == at("11:10")


def test_in_transit_earliest_never_before_now(conn):
    e = est(conn, "SHP1013", now=at("10:50"))  # range 10:30-11:30, but it is 10:50
    assert e.earliest == at("10:50") and e.latest == at("11:30")
    late = est(conn, "SHP1013", now=at("12:00"))  # declared ETA already passed
    assert late.earliest == at("12:00") and late.latest >= late.earliest


def test_departure_adjusted_later(conn):
    # SHP1007: no ETA updates; planned 06:00, left 06:10, original ETA 09:50
    e = est(conn, "SHP1007")
    assert (e.point, e.confidence, e.source) == (at("10:00"), "MEDIUM", "DEPARTURE_ADJUSTED")
    assert (e.earliest, e.latest) == (at("10:00") - timedelta(minutes=15), at("10:15"))
    assert e.earliest >= NOW


def test_departure_adjusted_shifts_earlier_too(conn):
    e = est(conn, "SHP1007", actual_departure_ts=at("05:50"))
    assert e.point == at("09:40")


def test_not_departed(conn):
    # SHP1018: ASSIGNED, planned departure 08:00, no departure yet, original ETA 11:50
    e = est(conn, "SHP1018", now=at("08:25"))
    assert (e.point, e.confidence, e.source) == (at("12:15"), "LOW", "NOT_DEPARTED")
    assert (e.earliest, e.latest) == (at("11:45"), at("12:45"))


def test_original_plan(conn):
    e = est(conn, "SHP1018", now=at("07:00"))  # before planned departure
    assert (e.point, e.confidence, e.source) == (at("11:50"), "HIGH", "ORIGINAL_PLAN")
    assert e.earliest == e.latest == at("11:50")


@pytest.mark.parametrize("sid", ["SHP1002", "SHP1010", "SHP1017"])
def test_estimate_is_pure(conn, sid):
    assert est(conn, sid) == est(conn, sid)
