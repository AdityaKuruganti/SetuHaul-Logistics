"""Seed loader: SQLite snapshot -> PostgreSQL.

Reads the supplied snapshot read-only (never modified), converts types according to the
PostgreSQL column types, and inserts every supplied table in FK order. Re-running does not
duplicate rows (ON CONFLICT DO NOTHING on the primary key).

Derived rows (documented, not part of the supplied data):
  * customer_accounts: one per distinct shipments.customer_name. id = CUST-<SLUG>, created_at from the
    injected clock. No
    customer_users are created (the data has no customer emails).
  * capacity_claims: one per appointment whose status is PENDING_CONFIRMATION / CONFIRMED /
    IN_PROGRESS (-> REQUESTED / CONFIRMED / IN_PROGRESS) so claim occupancy matches the seeded
    bookings. Idempotency key 'seed:<appointment_id>'. created_by_type: DRIVER_CHAT -> DRIVER,
    WAREHOUSE / MANUAL_OVERRIDE -> OPS, PLANNER / SCHEDULING_TOOL -> SYSTEM. If a claim
    constraint fails the load raises: constraints are never weakened to make the seed fit.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, Engine, text

from setuhaul.clock import Clock, SystemClock
from setuhaul.config import get_settings

# FK order (parents first).
SUPPLIED_TABLES = [
    "carriers", "vehicle_types", "facilities", "drivers", "vehicles", "docks", "facility_contacts",
    "facility_rules", "shipments", "eta_updates", "appointment_slots", "appointments",
    "dock_status_events", "facility_checkins", "chat_threads", "chat_messages", "driver_exceptions",
    "operational_messages",
]
# Tables with a self-referencing FK: (table, pk, fk column).
SELF_REFS = {
    "appointments": ("appointment_id", "replaced_appointment_id"),
    "operational_messages": ("operational_message_id", "reply_to_message_id"),
}
ACTIVE_APPOINTMENT_TO_CLAIM_STATUS = {
    "PENDING_CONFIRMATION": "REQUESTED",
    "CONFIRMED": "CONFIRMED",
    "IN_PROGRESS": "IN_PROGRESS",
}
BOOKING_SOURCE_TO_ACTOR = {
    "DRIVER_CHAT": "DRIVER",
    "WAREHOUSE": "OPS",
    "MANUAL_OVERRIDE": "OPS",
    "PLANNER": "SYSTEM",
    "SCHEDULING_TOOL": "SYSTEM",
}


def snapshot_path(path: str | Path | None = None) -> Path:
    p = Path(path or get_settings().sqlite_snapshot_path)
    if not p.is_absolute():
        p = Path(__file__).resolve().parents[3] / p
    return p


def open_snapshot(path: str | Path | None = None) -> sqlite3.Connection:
    uri = snapshot_path(path).as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _pg_column_types(conn: Connection, table: str) -> dict[str, str]:
    rows = conn.execute(
        text("SELECT column_name, data_type FROM information_schema.columns "
             "WHERE table_schema = current_schema() AND table_name = :t"),
        {"t": table},
    )
    return {name: data_type for name, data_type in rows}


def _convert(value: Any, pg_type: str) -> Any:
    if value is None:
        return None
    if pg_type == "timestamp with time zone":
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError(f"timestamp without offset in snapshot: {value!r}")
        return parsed
    if pg_type == "time without time zone":
        return time.fromisoformat(value)
    if pg_type == "date":
        return date.fromisoformat(value)
    if pg_type == "boolean":
        return bool(value)
    return value


def _order_self_refs(rows: list[dict[str, Any]], pk: str, fk: str) -> list[dict[str, Any]]:
    """Order rows so a referenced row is always inserted before the row that references it."""
    remaining = list(rows)
    done: set[Any] = set()
    ordered: list[dict[str, Any]] = []
    ids = {r[pk] for r in rows}
    while remaining:
        progressed = [r for r in remaining if r[fk] is None or r[fk] in done or r[fk] not in ids]
        if not progressed:
            raise ValueError("cycle in self-referencing rows")
        for r in progressed:
            done.add(r[pk])
        ordered.extend(progressed)
        remaining = [r for r in remaining if r not in progressed]
    return ordered


def deleted_shipment_ids(pg: Connection) -> set[str]:
    """Shipments an OPS_LEAD deleted (tombstones, migration 0017): the seed must not bring them back."""
    if not pg.execute(text("SELECT to_regclass('deleted_shipments') IS NOT NULL")).scalar_one():
        return set()
    return {r[0] for r in pg.execute(text("SELECT shipment_id FROM deleted_shipments"))}


def load_supplied(pg: Connection, sqlite_conn: sqlite3.Connection) -> dict[str, int]:
    """Insert supplied tables. Returns rows newly inserted per table. Rows of a tombstoned (deleted) shipment are
    skipped: the shipment, its threads and messages, appointments, ETA rows and so on."""
    inserted: dict[str, int] = {}
    dead = deleted_shipment_ids(pg)
    dead_threads: set[Any] = set()
    dead_appointments: set[Any] = set()
    for table in SUPPLIED_TABLES:
        types = _pg_column_types(pg, table)
        src_rows = sqlite_conn.execute(f"SELECT * FROM {table}").fetchall()
        if not src_rows:
            inserted[table] = 0
            continue
        columns = list(src_rows[0].keys())
        rows = [{c: _convert(r[c], types[c]) for c in columns} for r in src_rows]
        if dead:
            rows = _drop_deleted(table, rows, dead, dead_threads, dead_appointments)
            if not rows:
                inserted[table] = 0
                continue
        if table in SELF_REFS:
            pk, fk = SELF_REFS[table]
            rows = _order_self_refs(rows, pk, fk)
        sql = text(
            f"INSERT INTO {table} ({', '.join(columns)}) "
            f"VALUES ({', '.join(':' + c for c in columns)}) ON CONFLICT DO NOTHING"
        )
        count = 0
        for row in rows:  # one at a time: self-referencing rows must see earlier inserts
            count += pg.execute(sql, row).rowcount
        inserted[table] = count
    return inserted


def _drop_deleted(table: str, rows: list[dict[str, Any]], dead: set[str], dead_threads: set[Any],
                  dead_appointments: set[Any]) -> list[dict[str, Any]]:
    """Remove rows that belong to a deleted shipment (and collect the ids their child tables point at)."""
    if table == "shipments":
        return [r for r in rows if r["shipment_id"] not in dead]
    if table == "chat_messages":
        return [r for r in rows if r["thread_id"] not in dead_threads]
    if rows and "shipment_id" in rows[0]:
        gone = [r for r in rows if r["shipment_id"] in dead]
        if table == "chat_threads":
            dead_threads.update(r["thread_id"] for r in gone)
        if table == "appointments":
            dead_appointments.update(r["appointment_id"] for r in gone)
        rows = [r for r in rows if r["shipment_id"] not in dead]
    if table in ("appointments", "operational_messages") and dead_appointments:
        for r in rows:
            if r.get("replaced_appointment_id") in dead_appointments:
                r["replaced_appointment_id"] = None
    return rows


def _slug(name: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "-", name.upper()).strip("-")


def load_customer_accounts(pg: Connection, now: datetime) -> int:
    result = pg.execute(
        text(
            """
            INSERT INTO customer_accounts (customer_account_id, customer_name, created_at)
            SELECT DISTINCT 'CUST-' || trim(both '-' from regexp_replace(upper(customer_name), '[^A-Z0-9]+', '-', 'g')),
                            customer_name, :now
            FROM shipments
            ON CONFLICT (customer_name) DO NOTHING
            """
        ),
        {"now": now},
    )
    return result.rowcount


def load_capacity_claims(pg: Connection) -> int:
    rows = pg.execute(
        text(
            """
            SELECT a.appointment_id, a.shipment_id, a.slot_id, a.appointment_status, a.booking_source,
                   a.booked_at, a.confirmed_at, a.updated_at,
                   s.facility_id, s.slot_start_ts, s.slot_end_ts
            FROM appointments a JOIN appointment_slots s ON s.slot_id = a.slot_id
            WHERE a.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
              -- idempotent re-seed: appointments booked later through the app already own claims
              AND NOT EXISTS (SELECT 1 FROM capacity_claims c
                              WHERE c.appointment_id = a.appointment_id OR c.slot_id = a.slot_id)
            ORDER BY a.appointment_id
            """
        )
    ).mappings().all()
    count = 0
    for r in rows:
        result = pg.execute(
            text(
                """
                INSERT INTO capacity_claims
                    (shipment_id, slot_id, facility_id, window_start, window_end, status, appointment_id,
                     idempotency_key, requested_at, confirmed_at, created_by_type, created_by_ref,
                     created_at, updated_at)
                VALUES (:shipment_id, :slot_id, :facility_id, :window_start, :window_end, :status,
                        :appointment_id, :key, :requested_at, :confirmed_at, :actor_type, :actor_ref,
                        :created_at, :updated_at)
                ON CONFLICT (idempotency_key) DO NOTHING
                """
            ),
            {
                "shipment_id": r["shipment_id"],
                "slot_id": r["slot_id"],
                "facility_id": r["facility_id"],
                "window_start": r["slot_start_ts"],
                "window_end": r["slot_end_ts"],
                "status": ACTIVE_APPOINTMENT_TO_CLAIM_STATUS[r["appointment_status"]],
                "appointment_id": r["appointment_id"],
                "key": f"seed:{r['appointment_id']}",
                "requested_at": r["booked_at"] if r["appointment_status"] == "PENDING_CONFIRMATION" else None,
                "confirmed_at": r["confirmed_at"],
                "actor_type": BOOKING_SOURCE_TO_ACTOR[r["booking_source"]],
                "actor_ref": r["booking_source"],
                "created_at": r["booked_at"],
                "updated_at": r["updated_at"],
            },
        )
        count += result.rowcount
    return count


SEED_ACTOR = "seed"


def backfill_facility_events(pg: Connection) -> int:
    """Turn the supplied `facility_checkins` timestamps into `facility_events`, so trucks that were already at the
    facility in the snapshot (SHP1002 at a dock, SHP1003-1005 in the yard) are part of the official record the gate
    screen, the sweeper and the step rules read. One event per step that has a timestamp (GATE_IN, YARD_QUEUE,
    SEND_TO_DOCK + DOCK_IN, UNLOAD_START, UNLOAD_END, GATE_OUT), source OPS_MANUAL, recorded_by 'seed', booked
    (is_unbooked = false). A shipment that already has events is skipped, so the seed stays idempotent."""
    import json

    rows = pg.execute(text("""
        SELECT c.shipment_id, c.facility_id, c.gate_in_ts, c.yard_queue_enter_ts, c.dock_in_ts, c.unload_start_ts,
               c.unload_end_ts, c.gate_out_ts, c.actual_dock_id, c.arrival_state, s.current_status,
               (SELECT x.claim_id::text FROM capacity_claims x WHERE x.shipment_id = c.shipment_id AND x.run_index = 0
                  AND x.status IN ('CONFIRMED','IN_PROGRESS','COMPLETED') ORDER BY x.created_at DESC LIMIT 1) AS claim_id
        FROM facility_checkins c JOIN shipments s ON s.shipment_id = c.shipment_id
        WHERE NOT EXISTS (SELECT 1 FROM facility_events e WHERE e.shipment_id = c.shipment_id)
        ORDER BY c.checkin_id""")).mappings().all()
    count = 0
    for r in rows:
        steps = [("GATE_IN", r["gate_in_ts"], None), ("YARD_QUEUE", r["yard_queue_enter_ts"] or r["gate_in_ts"], None),
                 ("SEND_TO_DOCK", r["dock_in_ts"], r["actual_dock_id"]), ("DOCK_IN", r["dock_in_ts"], r["actual_dock_id"]),
                 ("UNLOAD_START", r["unload_start_ts"], r["actual_dock_id"]), ("UNLOAD_END", r["unload_end_ts"], None),
                 ("GATE_OUT", r["gate_out_ts"], None)]
        if r["gate_in_ts"] is None:
            continue
        details = json.dumps({"seeded": True, "claim_id": r["claim_id"], "prev_status": "IN_TRANSIT",
                              "arrival_state": r["arrival_state"]})
        for step, ts, dock in steps:
            if ts is None:
                continue
            pg.execute(text("""INSERT INTO facility_events (shipment_id, facility_id, event_type, dock_id, event_ts,
                               recorded_at, source, recorded_by, details)
                               VALUES (:s, :f, :t, :d, :ts, :ts, 'OPS_MANUAL', :by, CAST(:det AS jsonb))"""),
                       {"s": r["shipment_id"], "f": r["facility_id"], "t": step, "d": dock, "ts": ts,
                        "by": SEED_ACTOR, "det": details})
            count += 1
    return count


def seed(engine: Engine, path: str | Path | None = None, clock: Clock | None = None) -> dict[str, int]:
    """Load supplied + derived rows in one transaction. Idempotent. Derived rows are stamped with `clock`."""
    clock = clock or SystemClock()
    sqlite_conn = open_snapshot(path)
    try:
        with engine.begin() as pg:
            counts = load_supplied(pg, sqlite_conn)
            counts["customer_accounts"] = load_customer_accounts(pg, clock.now())
            counts["capacity_claims"] = load_capacity_claims(pg)
            counts["facility_events"] = backfill_facility_events(pg)
    finally:
        sqlite_conn.close()
    return counts
