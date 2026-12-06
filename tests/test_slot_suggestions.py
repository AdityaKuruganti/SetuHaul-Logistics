"""'Suggest best slot': GET /ops/shipments/{id}/slot-suggestions is read-only, ranked by the B6 rules, OPS / OPS_LEAD only.
Real PostgreSQL, FakeClock (06:00 IST), signed-in TestClient."""
from __future__ import annotations

from datetime import datetime

from tests.ops_fixtures import *  # noqa: F401,F403
from tests.ops_fixtures import NOW, ist, key

URL = "/api/ops/shipments/{}/slot-suggestions"


def at(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def table_counts(world):
    return (world.count("capacity_claims"), world.count("appointments"), world.count("idempotency_keys"))


def test_ranked_order_reasons_and_nothing_is_held(ops, world, make_world):
    w = make_world(docks=2)
    a, b = w.shipments(2)
    taken = ops.post("/api/ops/bookings/book-initial", {"shipment_id": b, "start_slot_id": w.slot(0, 7)})
    assert taken.status_code == 200
    before = table_counts(w)
    r = ops.get(URL.format(a), limit=4)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["feasible"] is True and body["reasons"] == []
    opts = body["options"]
    assert [o["rank"] for o in opts] == [1, 2, 3, 4]
    starts = [at(o["window_start"]) for o in opts]
    assert starts == sorted(starts) and starts[0] == ist(7)
    first = opts[0]
    assert first["dock_code"] == "D2" and first["slot_count"] == 1 and first["start_slot_id"] == w.slot(1, 7)
    assert "earliest feasible" in first["reasons"] and any(x.startswith("dock type match") for x in first["reasons"])
    assert first["slack_min"] == 10  # 60-minute run, 45 min unload + 5 min buffer
    assert body["eta_confidence"] and body["eta_earliest"] and body["eta_latest"]
    assert table_counts(w) == before  # suggesting reserves nothing
    assert w.count("capacity_claims", "shipment_id = :s", s=a) == 0


def test_role_scoping(make_api, world):
    sid = world.shipments(1)[0]
    from fastapi.testclient import TestClient
    assert TestClient(make_api("OPS", login=False).client.app).get(URL.format(sid)).status_code == 401
    assert make_api("STAFF", world.facility_id).get(URL.format(sid)).status_code == 403
    assert make_api("OPS_LEAD").get(URL.format(sid)).status_code == 200
    assert make_api("OPS").get(URL.format(sid)).status_code == 200


def test_unknown_shipment_and_invalid_order(ops, world):
    assert ops.get(URL.format("NOPE")).status_code == 404
    sid = world.shipments(1)[0]
    world.invalidate(sid)
    body = ops.get(URL.format(sid)).json()
    assert body["feasible"] is False and body["options"] == [] and "ORDER_INVALID" in body["reasons"]


def test_no_feasible_window_gives_reason_codes(ops, make_world):
    w = make_world(docks=1, hours=range(7, 10))
    (sid,) = w.shipments(1, eta_hour=23)  # arrives after every slot
    body = ops.get(URL.format(sid)).json()
    assert body["feasible"] is False and body["options"] == [] and body["reasons"]
    assert w.count("capacity_claims", "shipment_id = :s", s=sid) == 0


def test_nine_slot_load_is_rejected_with_run_exceeds_max_slots(ops, make_world):
    w = make_world(docks=1)  # 12 hourly slots
    (sid,) = w.shipments(1, unload_min=535)  # 535 + 5 buffer = 9 slots > max 8
    body = ops.get(URL.format(sid)).json()
    assert body["feasible"] is False and body["options"] == []
    assert "RUN_EXCEEDS_MAX_SLOTS" in body["reasons"]
    ok, = w.shipments(1, unload_min=475)  # exactly 8 slots is allowed
    got = ops.get(URL.format(ok)).json()
    assert got["feasible"] is True and got["options"][0]["slot_count"] == 8


def test_all_slots_taken_reports_no_free_slot(ops, make_world):
    w = make_world(docks=1, hours=range(7, 9))
    a, b = w.shipments(2)
    for h in (7, 8):
        s, = w.shipments(1)
        assert ops.post("/api/ops/bookings/book-initial", {"shipment_id": s, "start_slot_id": w.slot(0, h)}).status_code == 200
    body = ops.get(URL.format(b)).json()
    assert body["feasible"] is False and "NO_FREE_SLOT" in body["reasons"]


def test_suggest_then_book_taken_slot_conflicts_and_refreshes(ops, make_world):
    w = make_world(docks=1)
    a, b = w.shipments(2)
    best = ops.get(URL.format(a)).json()["options"][0]
    assert ops.post("/api/ops/bookings/book-initial", {"shipment_id": b, "start_slot_id": best["start_slot_id"]}).status_code == 200
    late = ops.post("/api/ops/bookings/book-initial", {"shipment_id": a, "start_slot_id": best["start_slot_id"]}, k=key("sg"))
    assert late.status_code == 409 and late.json()["outcome"] in ("SLOT_NOT_FREE", "WINDOW_TAKEN")
    assert w.count("capacity_claims", "shipment_id = :s", s=a) == 0
    again = ops.get(URL.format(a)).json()["options"][0]
    assert again["start_slot_id"] != best["start_slot_id"]
    assert ops.post("/api/ops/bookings/book-initial", {"shipment_id": a, "start_slot_id": again["start_slot_id"]}).status_code == 200


# ------------------------------------------------------------------------------------------------ manual run length
BOOK = "/api/ops/bookings/book-initial"


def test_picker_lists_free_open_slots_per_dock_for_the_day(ops, make_world, make_api):
    w = make_world(docks=2, hours=range(7, 10))
    a, b = w.shipments(2)
    assert ops.post(BOOK, {"shipment_id": b, "start_slot_id": w.slot(0, 8)}).status_code == 200
    w.set_slot_status(1, 9, "BLOCKED")
    body = ops.get(f"/api/ops/shipments/{a}/slot-picker", day="2026-08-10").json()
    assert body["max_run_slots"] == 8 and body["required_min"] == 50 and body["facility_id"] == w.facility_id
    free = {d["dock_code"]: [s["slot_id"] for s in d["slots"]] for d in body["docks"]}
    assert free["D1"] == [w.slot(0, 7), w.slot(0, 9)] and free["D2"] == [w.slot(1, 7), w.slot(1, 8)]
    assert make_api("STAFF", w.facility_id).get(f"/api/ops/shipments/{a}/slot-picker").status_code == 403
    assert ops.get("/api/ops/shipments/NOPE/slot-picker").status_code == 404


def test_manual_run_lengths_one_to_eight_nine_refused_and_too_short_refused(ops, make_world):
    w = make_world(docks=1)  # 12 hourly slots
    (short,) = w.shipments(1)  # needs 1 slot
    (long_,) = w.shipments(1, unload_min=200)  # needs 205 min = 4 slots of 60
    r = ops.post(BOOK, {"shipment_id": long_, "start_slot_id": w.slot(0, 7), "slot_count": 3})
    assert r.status_code == 422 and "UNLOAD_EXCEEDS_SLOT" in r.json()["reasons"]
    assert w.count("capacity_claims", "shipment_id = :s", s=long_) == 0
    r = ops.post(BOOK, {"shipment_id": short, "start_slot_id": w.slot(0, 7), "slot_count": 9})
    assert r.status_code == 422 and "RUN_EXCEEDS_MAX_SLOTS" in r.json()["reasons"]
    for n, hour in ((1, 7), (2, 8), (3, 10)):  # a longer-than-needed run is allowed: ops chose it
        s, = w.shipments(1)
        r = ops.post(BOOK, {"shipment_id": s, "start_slot_id": w.slot(0, hour), "slot_count": n})
        assert r.status_code == 200 and r.json()["slot_count"] == n, r.json()
        assert w.count("capacity_claims", "shipment_id = :s AND status = 'CONFIRMED'", s=s) == n
    ok, = w.shipments(1, unload_min=200)
    r = ops.post(BOOK, {"shipment_id": ok, "start_slot_id": w.slot(0, 13), "slot_count": 4})
    assert r.status_code == 200 and r.json()["slot_count"] == 4


def test_manual_eight_slots_and_not_contiguous_and_taken(ops, make_world):
    w = make_world(docks=1)
    a, b, c = w.shipments(3)
    r = ops.post(BOOK, {"shipment_id": a, "start_slot_id": w.slot(0, 7), "slot_count": 8})
    assert r.status_code == 200 and r.json()["slot_count"] == 8
    # end of the grid: only 3 slots remain after 16:00 -> not enough contiguous slots
    r = ops.post(BOOK, {"shipment_id": b, "start_slot_id": w.slot(0, 16), "slot_count": 4})
    assert r.status_code == 422 and "RUN_NOT_CONTIGUOUS" in r.json()["reasons"]
    r = ops.post(BOOK, {"shipment_id": b, "start_slot_id": w.slot(0, 14), "slot_count": 2})
    assert r.status_code == 409 and r.json()["outcome"] in ("SLOT_NOT_FREE", "WINDOW_TAKEN")
    assert w.count("capacity_claims", "shipment_id = :s", s=b) == 0


def test_manual_run_still_obeys_dock_rules_and_hours(ops, make_world):
    w = make_world(docks=1, hours=range(7, 10))
    a, = w.shipments(1)
    w.set_slot_status(0, 8, "BLOCKED")
    r = ops.post(BOOK, {"shipment_id": a, "start_slot_id": w.slot(0, 7), "slot_count": 2})
    assert r.status_code == 422 and r.json()["reasons"]  # slot 8:00 is not OPEN: no override
    assert w.count("capacity_claims", "shipment_id = :s", s=a) == 0


def test_manual_concurrent_bookings_exactly_one_wins(ops, make_world, make_api):
    from concurrent.futures import ThreadPoolExecutor
    w = make_world(docks=1)
    ships = w.shipments(6)
    apis = [make_api("OPS") for _ in ships]

    def go(i):
        return apis[i].post(BOOK, {"shipment_id": ships[i], "start_slot_id": w.slot(0, 8), "slot_count": 3}).status_code
    with ThreadPoolExecutor(6) as ex:
        codes = list(ex.map(go, range(6)))
    assert codes.count(200) == 1 and all(c in (200, 409) for c in codes), codes
    assert w.count("capacity_claims", "status = 'CONFIRMED' AND shipment_id = ANY(:s)", s=ships) == 3


BY_ORDER = "/api/ops/orders/{}/slot-suggestions"


def test_by_order_reference_matches_shipment_endpoint_and_reserves_nothing(ops, world):
    sid = world.shipments(1)[0]
    ref = world.one("SELECT order_reference r FROM shipments WHERE shipment_id=:s", s=sid)["r"]
    before = table_counts(world)
    r = ops.get(BY_ORDER.format(ref), limit=3)
    assert r.status_code == 200
    assert r.json() == ops.get(URL.format(sid), limit=3).json()
    assert table_counts(world) == before


def test_by_order_reference_404_409_403(ops, make_api, world):
    sid = world.shipments(1)[0]
    ref = world.one("SELECT order_reference r FROM shipments WHERE shipment_id=:s", s=sid)["r"]
    r = ops.get(BY_ORDER.format("NO-SUCH-ORDER"))
    assert r.status_code == 404 and "ORDER_NOT_FOUND" in r.text
    assert make_api("STAFF", world.facility_id).get(BY_ORDER.format(ref)).status_code == 403
    assert make_api("OPS_LEAD").get(BY_ORDER.format(ref)).status_code == 200
    # order_reference is UNIQUE in the schema; the 409 branch is defensive, so lift the constraint just for this check
    other = world.shipments(1)[0]
    from sqlalchemy import text as _t

    def run(sql, **p):
        with world.engine.begin() as c:
            c.execute(_t(sql), p)

    run("DROP INDEX ux_shipments_order_reference_norm")
    run("ALTER TABLE shipments DROP CONSTRAINT shipments_order_reference_key")
    try:
        run("UPDATE shipments SET order_reference = :r WHERE shipment_id = :s", r=ref, s=other)
        r = ops.get(BY_ORDER.format(ref))
        assert r.status_code == 409 and "ORDER_REFERENCE_AMBIGUOUS" in r.text
    finally:
        run("UPDATE shipments SET order_reference = 'DUP-' || shipment_id WHERE shipment_id = :s", s=other)
        run("ALTER TABLE shipments ADD CONSTRAINT shipments_order_reference_key UNIQUE (order_reference)")
        run("CREATE UNIQUE INDEX ux_shipments_order_reference_norm ON shipments (upper(btrim(order_reference)))")


def test_distinct_starts_lists_different_times_not_one_time_on_every_dock(ops_engine, make_world, settings):
    """Driver tool view: one option per start time (best dock kept); the ops view still compares every dock."""
    from setuhaul.scheduling.suggest import suggest_slots
    w = make_world(docks=3)
    sid = w.shipments(1)[0]
    with ops_engine.connect() as conn:
        every = suggest_slots(conn, sid, NOW, settings, limit=6)["options"]
        distinct = suggest_slots(conn, sid, NOW, settings, limit=3, distinct_starts=True)["options"]
    assert len({o["window_start"] for o in every[:3]}) < 3  # the same earliest time on several docks
    starts = [o["window_start"] for o in distinct]
    assert len(distinct) == 3 and len(set(starts)) == 3
    assert distinct[0]["window_start"] == every[0]["window_start"] and distinct[0]["dock_id"] == every[0]["dock_id"]
