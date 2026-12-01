"""Prints real engine output on the supplied seed (read-only) for the submission decision register.
Run: pytest -q -s -p no:cacheprovider tests/test_submission_evidence.py   (output saved in docs/submission/decision-evidence-raw.txt)
"""
from __future__ import annotations

from datetime import timedelta, timezone

from sqlalchemy import text

from setuhaul.config import Settings
from setuhaul.eta.service import estimate_eta
from setuhaul.scheduling.suggest import suggest_slots
from tests.conftest import SEED_CLOCK_START
from tests.feasibility_helpers import bundle
from tests.test_feasibility_seeded import seeded_report


def _hm(ts):
    return ts.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime("%H:%M") if ts else "-"


def test_print_evidence(conn, capsys):
    s = Settings()
    now = SEED_CLOCK_START
    with capsys.disabled():
        print("\n##### D3: ETA rule applied to two seeded driver messages (now = 04 Aug 2026 08:00 IST)")
        for sid, msg in (("SHP1006", "Traffic after Shahpura. Reaching around 11:20. Any slot after 12?"),
                         ("SHP1013", "I am late by one hour.")):
            b = bundle(conn, sid)
            e = estimate_eta(b.shipment, b.eta_updates, now, s)
            print(f"{sid} | message: {msg!r}\n  original plan ETA {_hm(b.shipment.original_eta_ts)} -> point {_hm(e.point)} "
                  f"range {_hm(e.earliest)}-{_hm(e.latest)} confidence={e.confidence} source={e.source}")

        print("\n##### D4: feasibility check (default WITHIN_SLOT rule) of the seeded booking of three shipments")
        rep = seeded_report(conn, settings=s)
        for sid in ("SHP1003", "SHP1005", "SHP1014"):
            status, slot_id, r = rep[sid]
            print(f"{sid} {status} {slot_id}: feasible={r.feasible} reasons={list(r.reasons)} warnings={list(r.warnings)}")

        print("\n##### D7/D10: suggest_slots (ranked, reserves nothing) for the competing standard-dock trucks and the no-slot reefer")
        for sid in ("SHP1006", "SHP1012", "SHP1013", "SHP1014", "SHP1015"):
            sug = suggest_slots(conn, sid, now, s, limit=3)
            pr = conn.execute(text("SELECT priority_code, load_weight_kg FROM shipments WHERE shipment_id = :s"), {"s": sid}).one()
            print(f"{sid} priority={pr[0]} load={pr[1]}kg feasible={sug.get('feasible')} eta={_hm(sug.get('eta_point'))} "
                  f"conf={sug.get('eta_confidence')} reasons={sug.get('reasons')}")
            for o in sug.get("options", []):
                print(f"   #{o['rank']} {o['dock_code']} {_hm(o['window_start'])}-{_hm(o['window_end'])} slots={o['slot_count']} "
                      f"tier={o['fit_tier']} warnings={o['warnings']} why={o['reasons']}")
