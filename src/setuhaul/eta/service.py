"""ETA estimate: pure function, time passed in. No I/O."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Sequence

from setuhaul.config import Settings
from setuhaul.feasibility.facts import EtaUpdateFacts, ShipmentFacts

HIGH, MEDIUM, LOW = "HIGH", "MEDIUM", "LOW"


@dataclass(frozen=True)
class EtaEstimate:
    point: datetime
    earliest: datetime
    latest: datetime
    confidence: str
    source: str


def _width(confidence: str, settings: Settings) -> timedelta:
    minutes = {
        HIGH: settings.eta_uncertainty_min_high,
        MEDIUM: settings.eta_uncertainty_min_medium,
        LOW: settings.eta_uncertainty_min_low,
    }.get(confidence, settings.eta_uncertainty_min_low)
    return timedelta(minutes=minutes)


def latest_update(updates: Sequence[EtaUpdateFacts]) -> EtaUpdateFacts | None:
    """Latest by created_at, ties by eta_update_id (same ordering as v_latest_eta)."""
    return max(updates, key=lambda u: (u.created_at, u.eta_update_id), default=None)


def estimate_eta(
    shipment: ShipmentFacts, eta_updates: Sequence[EtaUpdateFacts], now: datetime, settings: Settings
) -> EtaEstimate:
    upd = latest_update(eta_updates)
    if upd is not None:
        point, confidence, source = upd.declared_eta_ts, upd.confidence_code, upd.source_type
    elif shipment.actual_departure_ts is not None and shipment.planned_departure_ts is None:
        # Departed but no plan to measure the delay against: keep the original ETA, but it is
        # not a confirmed-plan estimate, so no HIGH confidence.
        point, confidence, source = shipment.original_eta_ts, MEDIUM, "DEPARTED_NO_PLAN"
    elif shipment.actual_departure_ts is not None:
        # Shifts both ways: an early departure moves the ETA earlier, a late one later.
        point = shipment.original_eta_ts + (shipment.actual_departure_ts - shipment.planned_departure_ts)
        confidence, source = MEDIUM, "DEPARTURE_ADJUSTED"
    elif shipment.planned_departure_ts is not None and now > shipment.planned_departure_ts:
        point = shipment.original_eta_ts + (now - shipment.planned_departure_ts)
        confidence, source = LOW, "NOT_DEPARTED"
    else:
        point, confidence, source = shipment.original_eta_ts, HIGH, "ORIGINAL_PLAN"

    w = _width(confidence, settings)
    earliest, latest = point - w, point + w
    if shipment.current_status == "IN_TRANSIT":
        # A truck still on the road cannot arrive in the past.
        earliest = max(earliest, now)
        latest = max(latest, earliest)
    return EtaEstimate(point=point, earliest=earliest, latest=latest, confidence=confidence, source=source)
