"""New SetuHaul tables: order checks, events, claims, waitlist, escalations, outbox, audit, metering.

All timestamps are timestamptz. Enums are CHECK constraints like the supplied schema.
Tables that carry shipment_id use it as the trace id. Metering / outbox / audit rows keep
shipment_id as a plain text trace id without an FK so history survives and non-order work
can be recorded.
"""
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

UPGRADE_SQL = [
    "CREATE EXTENSION IF NOT EXISTS btree_gist",
    """
CREATE FUNCTION forbid_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% on % is not allowed: table is append-only', TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'integrity_constraint_violation';
END;
$$""",
    """
CREATE TABLE order_checks (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shipment_id text NOT NULL REFERENCES shipments(shipment_id),
    checked_at timestamptz NOT NULL,
    result text NOT NULL CHECK (result IN ('VALID','INVALID')),
    priority_defaulted boolean NOT NULL DEFAULT false,
    failures jsonb NOT NULL DEFAULT '[]'::jsonb,
    is_current boolean NOT NULL DEFAULT true
)""",
    "CREATE UNIQUE INDEX ux_order_checks_current_per_shipment ON order_checks(shipment_id) WHERE is_current",
    """
CREATE TABLE pickup_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shipment_id text NOT NULL REFERENCES shipments(shipment_id),
    source text NOT NULL CHECK (source IN ('CARRIER_FEED','DRIVER_CHAT','OPS_MANUAL')),
    reported_order_reference text,
    departure_ts timestamptz NOT NULL,
    recorded_by text NOT NULL,
    recorded_at timestamptz NOT NULL,
    idempotency_key text UNIQUE
)""",
    "CREATE INDEX ix_pickup_events_shipment ON pickup_events(shipment_id)",
    """
CREATE TABLE facility_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shipment_id text REFERENCES shipments(shipment_id),
    facility_id text NOT NULL REFERENCES facilities(facility_id),
    event_type text NOT NULL
        CHECK (event_type IN ('GATE_IN','YARD_QUEUE','SEND_TO_DOCK','DOCK_IN','UNLOAD_START','UNLOAD_END','GATE_OUT')),
    dock_id text REFERENCES docks(dock_id),
    event_ts timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL,
    source text NOT NULL CHECK (source IN ('FACILITY_STAFF','OPS_MANUAL')),
    recorded_by text NOT NULL,
    is_late_entry boolean NOT NULL DEFAULT false,
    late_reason text,
    undone_at timestamptz,
    undone_by text,
    CONSTRAINT ck_facility_event_late_reason CHECK (NOT is_late_entry OR late_reason IS NOT NULL)
)""",
    "CREATE INDEX ix_facility_events_shipment ON facility_events(shipment_id, event_ts)",
    "CREATE INDEX ix_facility_events_facility ON facility_events(facility_id, event_ts)",
    """
CREATE TABLE driver_facility_reports (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shipment_id text NOT NULL REFERENCES shipments(shipment_id),
    driver_id text NOT NULL REFERENCES drivers(driver_id),
    facility_id text NOT NULL REFERENCES facilities(facility_id),
    report_type text NOT NULL CHECK (report_type IN ('GATE_IN','DOCK_IN','DELIVERED')),
    reported_ts timestamptz NOT NULL,
    received_at timestamptz NOT NULL,
    reported_dock_code text,
    chat_message_id text REFERENCES chat_messages(chat_message_id),
    idempotency_key text NOT NULL UNIQUE
)""",
    "CREATE INDEX ix_driver_facility_reports_shipment ON driver_facility_reports(shipment_id, reported_ts)",
    """
CREATE TABLE customer_accounts (
    customer_account_id text PRIMARY KEY,
    customer_name text NOT NULL UNIQUE,
    active_flag boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL
)""",
    """
CREATE TABLE customer_users (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_account_id text NOT NULL REFERENCES customer_accounts(customer_account_id),
    email text NOT NULL,
    display_name text NOT NULL,
    active_flag boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL,
    last_login_at timestamptz
)""",
    "CREATE UNIQUE INDEX ux_customer_users_email ON customer_users(lower(email))",
    """
CREATE TABLE usage_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at timestamptz NOT NULL,
    shipment_id text,
    thread_id text,
    component text NOT NULL,
    unit text NOT NULL,
    quantity numeric NOT NULL CHECK (quantity >= 0),
    provider text,
    model text,
    channel text,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb
)""",
    "CREATE INDEX ix_usage_events_shipment ON usage_events(shipment_id, occurred_at)",
    "CREATE INDEX ix_usage_events_unit_time ON usage_events(unit, occurred_at)",
    """
CREATE TRIGGER usage_events_append_only BEFORE UPDATE OR DELETE ON usage_events
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation()""",
    """
CREATE TRIGGER usage_events_no_truncate BEFORE TRUNCATE ON usage_events
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_mutation()""",
    """
CREATE TABLE price_book (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    unit text NOT NULL,
    provider text,
    model text,
    channel text,
    unit_price numeric NOT NULL CHECK (unit_price >= 0),
    per_quantity numeric NOT NULL CHECK (per_quantity > 0),
    currency text NOT NULL,
    effective_from timestamptz NOT NULL,
    effective_to timestamptz,
    CHECK (effective_to IS NULL OR effective_to > effective_from),
    CONSTRAINT price_book_no_overlap EXCLUDE USING gist (
        unit WITH =,
        (coalesce(provider, '')) WITH =,
        (coalesce(model, '')) WITH =,
        (coalesce(channel, '')) WITH =,
        tstzrange(effective_from, effective_to) WITH &&
    )
)""",
    """
CREATE TABLE capacity_claims (
    claim_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    shipment_id text NOT NULL REFERENCES shipments(shipment_id),
    slot_id text NOT NULL REFERENCES appointment_slots(slot_id),
    facility_id text NOT NULL REFERENCES facilities(facility_id),
    window_start timestamptz NOT NULL,
    window_end timestamptz NOT NULL,
    status text NOT NULL
        CHECK (status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS','EXPIRED','RELEASED','REJECTED','CANCELLED','COMPLETED','NO_SHOW')),
    appointment_id text REFERENCES appointments(appointment_id),
    idempotency_key text UNIQUE,
    held_at timestamptz,
    expires_at timestamptz,
    requested_at timestamptz,
    confirmed_at timestamptz,
    ended_at timestamptz,
    end_reason text,
    created_by_type text NOT NULL CHECK (created_by_type IN ('DRIVER','OPS','SYSTEM')),
    created_by_ref text,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    CHECK (window_end > window_start),
    CONSTRAINT ck_claim_held_needs_expiry CHECK (status <> 'HELD' OR expires_at IS NOT NULL),
    CONSTRAINT fk_claim_slot_window FOREIGN KEY (slot_id, facility_id, window_start, window_end)
        REFERENCES appointment_slots(slot_id, facility_id, slot_start_ts, slot_end_ts),
    CONSTRAINT fk_claim_appointment_slot FOREIGN KEY (appointment_id, slot_id)
        REFERENCES appointments(appointment_id, slot_id) MATCH SIMPLE
)""",
    """
CREATE UNIQUE INDEX ux_active_claim_per_slot ON capacity_claims(slot_id)
WHERE status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')""",
    """
CREATE UNIQUE INDEX ux_pending_claim_per_shipment ON capacity_claims(shipment_id)
WHERE status IN ('HELD','REQUESTED')""",
    """
CREATE UNIQUE INDEX ux_booked_claim_per_shipment ON capacity_claims(shipment_id)
WHERE status IN ('CONFIRMED','IN_PROGRESS')""",
    """
CREATE UNIQUE INDEX ux_claim_per_appointment ON capacity_claims(appointment_id)
WHERE appointment_id IS NOT NULL""",
    "CREATE INDEX ix_capacity_claims_expiry ON capacity_claims(expires_at) WHERE status = 'HELD'",
    """
CREATE TABLE waitlist_entries (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shipment_id text NOT NULL REFERENCES shipments(shipment_id),
    facility_id text NOT NULL REFERENCES facilities(facility_id),
    window_start timestamptz NOT NULL,
    window_end timestamptz NOT NULL,
    status text NOT NULL
        CHECK (status IN ('WAITING','OFFERED','ACCEPTED','DECLINED','EXPIRED','CANCELLED')),
    joined_at timestamptz NOT NULL,
    offered_at timestamptz,
    offer_expires_at timestamptz,
    offered_slot_id text REFERENCES appointment_slots(slot_id),
    idempotency_key text UNIQUE,
    CHECK (window_end > window_start)
)""",
    """
CREATE UNIQUE INDEX ux_waitlist_active_per_window ON waitlist_entries(shipment_id, facility_id, window_start)
WHERE status IN ('WAITING','OFFERED')""",
    """
CREATE TABLE escalations (
    escalation_id text PRIMARY KEY DEFAULT gen_random_uuid()::text,
    shipment_id text REFERENCES shipments(shipment_id),
    thread_id text REFERENCES chat_threads(thread_id),
    driver_id text REFERENCES drivers(driver_id),
    trigger_code text NOT NULL
        CHECK (trigger_code IN ('E1','E2','E3','E4','E5','E6','E7','E8','E9','E10','E11')),
    trigger_detail text,
    handoff jsonb NOT NULL,
    status text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','IN_PROGRESS','RESOLVED')),
    opened_at timestamptz NOT NULL,
    assigned_to text,
    resolved_at timestamptz,
    resolution text,
    dedupe_key text UNIQUE
)""",
    "CREATE INDEX ix_escalations_status ON escalations(status, opened_at)",
    """
CREATE TABLE outbox (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_type text NOT NULL,
    aggregate_type text NOT NULL,
    aggregate_id text NOT NULL,
    shipment_id text,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    available_at timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','DELIVERED','FAILED','DEAD')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error text,
    delivered_at timestamptz,
    dedupe_key text UNIQUE
)""",
    "CREATE INDEX ix_outbox_status_available ON outbox(status, available_at)",
    """
CREATE TABLE audit_log (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at timestamptz NOT NULL,
    actor_type text NOT NULL CHECK (actor_type IN ('DRIVER','OPS','STAFF','SYSTEM','AGENT')),
    actor_ref text,
    action text NOT NULL,
    entity_type text NOT NULL,
    entity_id text NOT NULL,
    shipment_id text,
    reason text,
    before jsonb,
    after jsonb
)""",
    "CREATE INDEX ix_audit_log_entity ON audit_log(entity_type, entity_id)",
    "CREATE INDEX ix_audit_log_shipment ON audit_log(shipment_id, occurred_at)",
    """
CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation()""",
    """
CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_mutation()""",
]

TABLES = [
    "audit_log", "outbox", "escalations", "waitlist_entries", "capacity_claims", "price_book",
    "usage_events", "customer_users", "customer_accounts", "driver_facility_reports",
    "facility_events", "pickup_events", "order_checks",
]


def upgrade() -> None:
    for stmt in UPGRADE_SQL:
        op.execute(stmt)


def downgrade() -> None:
    for t in TABLES:
        op.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
    op.execute("DROP FUNCTION IF EXISTS forbid_mutation()")
    op.execute("DROP EXTENSION IF EXISTS btree_gist")
