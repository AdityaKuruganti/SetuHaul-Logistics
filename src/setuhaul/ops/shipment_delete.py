"""Hard delete of one shipment and everything that belongs to it (ops console, OPS and OPS_LEAD). Plain code.

One transaction: the shipment row is locked FOR UPDATE first (the same first lock the capacity code takes), then every
dependent row is removed children-first. Freed slots become free again simply because their claims are gone (the slot
rows are never touched). Kept on purpose: `audit_log`, `usage_events`, `trace_spans` (append-only history, ids and
codes only). One `SHIPMENT_DELETED` audit row (actor, reason, counts) and one tombstone row are written, so the seed
loader does not bring a deleted seed shipment back. Message text and personal data never go into the audit row.
"""
from __future__ import annotations

from sqlalchemy import Connection, text

from setuhaul.clock import Clock
from setuhaul.ledger import write_audit

class NotFound(LookupError):
    pass


def _count(conn: Connection, sql: str, **p) -> int:
    return conn.execute(text(sql), p).rowcount


def _table_exists(conn: Connection, name: str) -> bool:
    return conn.execute(text("SELECT to_regclass(:n) IS NOT NULL"), {"n": f"public.{name}"}).scalar_one()


def delete_shipment_in_tx(conn: Connection, clock: Clock, *, shipment_id: str, actor_ref: str, reason: str,
                           actor_role: str | None = None) -> dict[str, int]:
    """Delete in the caller's transaction at any stage (also truck at the gate / in dock / unloading: its gate and
    dock record goes too). Raises NotFound (nothing has been changed then)."""
    row = conn.execute(text("SELECT current_status FROM shipments WHERE shipment_id = :s FOR UPDATE"),
                       {"s": shipment_id}).mappings().first()
    if row is None:
        raise NotFound(shipment_id)

    # Lock the shipment's claims, then its slots' claim rows are removed with them (order: shipment row, claims).
    conn.execute(text("SELECT 1 FROM capacity_claims WHERE shipment_id = :s ORDER BY claim_id FOR UPDATE"), {"s": shipment_id})
    p = {"s": shipment_id}
    counts: dict[str, int] = {}

    def run(table: str, sql: str) -> None:
        counts[table] = counts.get(table, 0) + _count(conn, sql, **p)

    threads = "(SELECT thread_id FROM chat_threads WHERE shipment_id = :s)"
    claims = "(SELECT claim_id FROM capacity_claims WHERE shipment_id = :s)"
    run("notifications", "DELETE FROM notifications WHERE outbox_id IN (SELECT id FROM outbox WHERE shipment_id = :s)")
    run("outbox", "DELETE FROM outbox WHERE shipment_id = :s")
    # other shipments' rows that point at this shipment's claims / appointments / messages are detached, not deleted
    conn.execute(text(f"UPDATE waitlist_entries SET accepted_claim_id = NULL WHERE accepted_claim_id IN {claims}"), p)
    conn.execute(text(f"UPDATE capacity_claims SET replaces_claim_id = NULL WHERE replaces_claim_id IN {claims} "
                      "AND shipment_id <> :s"), p)
    conn.execute(text("UPDATE pickup_events SET conflict_escalation_id = NULL WHERE shipment_id <> :s AND "
                      "conflict_escalation_id IN (SELECT escalation_id FROM escalations WHERE shipment_id = :s "
                      f"OR thread_id IN {threads})"), p)
    conn.execute(text("UPDATE appointments SET replaced_appointment_id = NULL WHERE shipment_id <> :s AND "
                      "replaced_appointment_id IN (SELECT appointment_id FROM appointments WHERE shipment_id = :s)"), p)
    conn.execute(text("UPDATE operational_messages SET reply_to_message_id = NULL WHERE shipment_id <> :s AND "
                      "reply_to_message_id IN (SELECT operational_message_id FROM operational_messages "
                      "WHERE shipment_id = :s)"), p)
    run("waitlist_entries", "DELETE FROM waitlist_entries WHERE shipment_id = :s")
    run("cancel_confirmations", "DELETE FROM cancel_confirmations WHERE shipment_id = :s")
    run("pickup_events", "DELETE FROM pickup_events WHERE shipment_id = :s")
    run("driver_facility_reports", "DELETE FROM driver_facility_reports WHERE shipment_id = :s")
    run("driver_exceptions", "DELETE FROM driver_exceptions WHERE shipment_id = :s")
    run("escalations", f"DELETE FROM escalations WHERE shipment_id = :s OR thread_id IN {threads}")
    run("message_intake", f"DELETE FROM message_intake WHERE thread_id IN {threads}")
    run("thread_controls", f"DELETE FROM thread_controls WHERE thread_id IN {threads}")
    for t in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):  # LangGraph, keyed by thread id
        if _table_exists(conn, t):
            run(t, f"DELETE FROM {t} WHERE thread_id IN {threads} OR thread_id = :s")
    run("chat_message_options", "DELETE FROM chat_message_options WHERE message_id IN "
                                 f"(SELECT chat_message_id FROM chat_messages WHERE thread_id IN {threads})")
    run("chat_messages", f"DELETE FROM chat_messages WHERE thread_id IN {threads}")
    run("chat_threads", "DELETE FROM chat_threads WHERE shipment_id = :s")
    run("operational_messages", "DELETE FROM operational_messages WHERE shipment_id = :s")
    # idempotency answers of this shipment's commands (no shipment column: matched by the stored answer / claim key)
    run("idempotency_keys",
        "DELETE FROM idempotency_keys WHERE response->>'shipment_id' = :s OR key IN "
        "(SELECT idempotency_key FROM capacity_claims WHERE shipment_id = :s AND idempotency_key IS NOT NULL)")
    run("capacity_claims", "DELETE FROM capacity_claims WHERE shipment_id = :s")
    run("appointments", "DELETE FROM appointments WHERE shipment_id = :s")
    for t in ("eta_updates", "facility_checkins", "facility_events", "order_checks", "ops_alerts",
              "shipment_access_codes", "portal_sessions", "order_tracking_ids", "handover_attempts",
              "order_import_rejections"):
        run(t, f"DELETE FROM {t} WHERE shipment_id = :s")
    run("shipments", "DELETE FROM shipments WHERE shipment_id = :s")

    now = clock.now()
    conn.execute(text("INSERT INTO deleted_shipments (shipment_id, deleted_at, deleted_by, reason) "
                      "VALUES (:s, :now, :by, :r) ON CONFLICT (shipment_id) DO UPDATE SET deleted_at = :now, "
                      "deleted_by = :by, reason = :r"), {"s": shipment_id, "now": now, "by": actor_ref, "r": reason})
    counts = {k: v for k, v in counts.items() if v}
    write_audit(conn, clock, action="SHIPMENT_DELETED", entity_type="shipment", entity_id=shipment_id,
                shipment_id=shipment_id, actor_type="OPS", actor_ref=actor_ref, reason=reason,
                before={"current_status": row["current_status"]}, after={"deleted_rows": counts, "stage_at_delete": row["current_status"],
                       "actor_role": actor_role})
    return counts
