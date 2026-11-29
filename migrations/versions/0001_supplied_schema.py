"""Supplied SQLite schema ported to PostgreSQL (table and column names kept).

Type mapping: ISO-8601 text timestamps -> timestamptz; facilities.open_time/close_time -> time;
facility_rules.effective_from/to -> date (data holds plain YYYY-MM-DD); 0/1 flags -> boolean.
"""
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

UPGRADE_SQL = [
    """
CREATE TABLE carriers (
    carrier_id text PRIMARY KEY,
    carrier_name text NOT NULL UNIQUE,
    contact_email text,
    contact_phone text,
    active_flag boolean NOT NULL DEFAULT true
)""",
    """
CREATE TABLE vehicle_types (
    vehicle_type_code text PRIMARY KEY,
    description text NOT NULL,
    default_capacity_kg integer NOT NULL CHECK (default_capacity_kg > 0),
    refrigerated_flag boolean NOT NULL DEFAULT false,
    typical_dock_type text NOT NULL
        CHECK (typical_dock_type IN ('STANDARD','REEFER','HEAVY','ANY'))
)""",
    """
CREATE TABLE facilities (
    facility_id text PRIMARY KEY,
    facility_name text NOT NULL UNIQUE,
    city text NOT NULL,
    state text NOT NULL,
    timezone text NOT NULL DEFAULT 'Asia/Kolkata',
    open_time time NOT NULL,
    close_time time NOT NULL,
    checkin_grace_min integer NOT NULL DEFAULT 30 CHECK (checkin_grace_min >= 0),
    default_unload_min integer NOT NULL DEFAULT 60 CHECK (default_unload_min > 0),
    active_flag boolean NOT NULL DEFAULT true
)""",
    """
CREATE TABLE drivers (
    driver_id text PRIMARY KEY,
    carrier_id text NOT NULL REFERENCES carriers(carrier_id),
    driver_name text NOT NULL,
    phone text NOT NULL UNIQUE,
    licence_number text NOT NULL UNIQUE,
    home_base_city text,
    driver_status text NOT NULL DEFAULT 'ACTIVE'
        CHECK (driver_status IN ('ACTIVE','OFF_DUTY','SUSPENDED','INACTIVE'))
)""",
    """
CREATE TABLE vehicles (
    vehicle_id text PRIMARY KEY,
    carrier_id text NOT NULL REFERENCES carriers(carrier_id),
    vehicle_type_code text NOT NULL REFERENCES vehicle_types(vehicle_type_code),
    registration_number text NOT NULL UNIQUE,
    capacity_kg integer NOT NULL CHECK (capacity_kg > 0),
    refrigeration_capable boolean NOT NULL DEFAULT false,
    active_flag boolean NOT NULL DEFAULT true
)""",
    """
CREATE TABLE docks (
    dock_id text PRIMARY KEY,
    facility_id text NOT NULL REFERENCES facilities(facility_id),
    dock_code text NOT NULL,
    dock_type text NOT NULL CHECK (dock_type IN ('STANDARD','REEFER','HEAVY')),
    supports_refrigerated boolean NOT NULL DEFAULT false,
    max_vehicle_weight_kg integer NOT NULL CHECK (max_vehicle_weight_kg > 0),
    dock_status text NOT NULL DEFAULT 'ACTIVE'
        CHECK (dock_status IN ('ACTIVE','MAINTENANCE','OUT_OF_SERVICE','INACTIVE')),
    UNIQUE (facility_id, dock_code)
)""",
    """
CREATE TABLE facility_contacts (
    contact_id text PRIMARY KEY,
    facility_id text NOT NULL REFERENCES facilities(facility_id),
    contact_role text NOT NULL,
    contact_name text NOT NULL,
    email text,
    phone text,
    active_flag boolean NOT NULL DEFAULT true
)""",
    """
CREATE TABLE facility_rules (
    rule_id text PRIMARY KEY,
    facility_id text NOT NULL REFERENCES facilities(facility_id),
    rule_type text NOT NULL,
    rule_value text NOT NULL,
    description text NOT NULL,
    effective_from date,
    effective_to date,
    active_flag boolean NOT NULL DEFAULT true
)""",
    """
CREATE TABLE shipments (
    shipment_id text PRIMARY KEY,
    order_reference text NOT NULL UNIQUE,
    carrier_id text NOT NULL REFERENCES carriers(carrier_id),
    driver_id text NOT NULL REFERENCES drivers(driver_id),
    vehicle_id text NOT NULL REFERENCES vehicles(vehicle_id),
    origin_name text NOT NULL,
    origin_city text NOT NULL,
    destination_facility_id text NOT NULL REFERENCES facilities(facility_id),
    customer_name text NOT NULL,
    product_category text NOT NULL,
    load_weight_kg integer NOT NULL CHECK (load_weight_kg > 0),
    pallet_count integer CHECK (pallet_count IS NULL OR pallet_count >= 0),
    required_dock_type text NOT NULL DEFAULT 'ANY'
        CHECK (required_dock_type IN ('ANY','STANDARD','REEFER','HEAVY')),
    temperature_control_required boolean NOT NULL DEFAULT false,
    priority_code text NOT NULL DEFAULT 'NORMAL'
        CHECK (priority_code IN ('LOW','NORMAL','HIGH','CRITICAL')),
    planned_departure_ts timestamptz NOT NULL,
    actual_departure_ts timestamptz,
    original_eta_ts timestamptz NOT NULL,
    latest_eta_ts timestamptz,
    expected_unload_min integer NOT NULL CHECK (expected_unload_min > 0),
    current_status text NOT NULL
        CHECK (current_status IN ('PLANNED','ASSIGNED','IN_TRANSIT','AT_GATE','WAITING','IN_DOCK','COMPLETED','CANCELLED')),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
)""",
    """
CREATE TABLE eta_updates (
    eta_update_id text PRIMARY KEY,
    shipment_id text NOT NULL REFERENCES shipments(shipment_id),
    source_type text NOT NULL
        CHECK (source_type IN ('ORIGINAL_PLAN','DRIVER_DECLARED','OPERATIONS_OVERRIDE','WAREHOUSE_ESTIMATE')),
    reported_by_driver_id text REFERENCES drivers(driver_id),
    declared_eta_ts timestamptz NOT NULL,
    confidence_code text NOT NULL DEFAULT 'MEDIUM'
        CHECK (confidence_code IN ('LOW','MEDIUM','HIGH')),
    delay_reason_code text
        CHECK (delay_reason_code IS NULL OR delay_reason_code IN ('TRAFFIC','BREAKDOWN','WEATHER','LATE_DEPARTURE','LOADING_DELAY','ROUTE_ISSUE','OTHER')),
    note text,
    created_at timestamptz NOT NULL
)""",
    """
CREATE TABLE appointment_slots (
    slot_id text PRIMARY KEY,
    facility_id text NOT NULL REFERENCES facilities(facility_id),
    dock_id text NOT NULL REFERENCES docks(dock_id),
    slot_start_ts timestamptz NOT NULL,
    slot_end_ts timestamptz NOT NULL,
    slot_status text NOT NULL DEFAULT 'OPEN'
        CHECK (slot_status IN ('OPEN','BLOCKED','CLOSED')),
    block_reason text,
    created_at timestamptz NOT NULL,
    CHECK (slot_end_ts > slot_start_ts),
    UNIQUE (dock_id, slot_start_ts, slot_end_ts),
    -- New (not in the supplied schema): target for capacity_claims' composite FK so a claim's
    -- facility and window can never differ from its slot.
    CONSTRAINT uq_slots_slot_facility_window UNIQUE (slot_id, facility_id, slot_start_ts, slot_end_ts)
)""",
    """
CREATE TABLE appointments (
    appointment_id text PRIMARY KEY,
    shipment_id text NOT NULL REFERENCES shipments(shipment_id),
    slot_id text NOT NULL REFERENCES appointment_slots(slot_id),
    appointment_status text NOT NULL
        CHECK (appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS','COMPLETED','CANCELLED','NO_SHOW','REJECTED')),
    booking_source text NOT NULL
        CHECK (booking_source IN ('PLANNER','DRIVER_CHAT','WAREHOUSE','SCHEDULING_TOOL','MANUAL_OVERRIDE')),
    is_current boolean NOT NULL DEFAULT true,
    booked_at timestamptz NOT NULL,
    confirmed_at timestamptz,
    cancelled_at timestamptz,
    cancellation_reason text,
    replaced_appointment_id text REFERENCES appointments(appointment_id),
    warehouse_confirmation_ref text,
    updated_at timestamptz NOT NULL,
    -- New: target for capacity_claims' composite FK (a claim's appointment is on the claim's slot).
    CONSTRAINT uq_appointments_id_slot UNIQUE (appointment_id, slot_id)
)""",
    """
CREATE TABLE dock_status_events (
    dock_event_id text PRIMARY KEY,
    dock_id text NOT NULL REFERENCES docks(dock_id),
    event_type text NOT NULL
        CHECK (event_type IN ('MAINTENANCE','BREAKDOWN','CAPACITY_REDUCTION','REOPENED','MANUAL_BLOCK')),
    event_start_ts timestamptz NOT NULL,
    event_end_ts timestamptz,
    reason text NOT NULL,
    created_at timestamptz NOT NULL,
    CHECK (event_end_ts IS NULL OR event_end_ts > event_start_ts)
)""",
    """
CREATE TABLE facility_checkins (
    checkin_id text PRIMARY KEY,
    shipment_id text NOT NULL UNIQUE REFERENCES shipments(shipment_id),
    facility_id text NOT NULL REFERENCES facilities(facility_id),
    gate_in_ts timestamptz,
    yard_queue_enter_ts timestamptz,
    dock_in_ts timestamptz,
    unload_start_ts timestamptz,
    unload_end_ts timestamptz,
    gate_out_ts timestamptz,
    arrival_state text
        CHECK (arrival_state IS NULL OR arrival_state IN ('EARLY','ON_TIME','LATE','NO_SHOW')),
    queue_state text
        CHECK (queue_state IS NULL OR queue_state IN ('NOT_QUEUED','WAITING_EARLY','WAITING_LATE','WAITING_DOCK_UNAVAILABLE','CALLED_TO_DOCK','IN_DOCK','COMPLETED')),
    queue_position integer CHECK (queue_position IS NULL OR queue_position > 0),
    actual_dock_id text REFERENCES docks(dock_id),
    notes text,
    updated_at timestamptz NOT NULL
)""",
    """
CREATE TABLE chat_threads (
    thread_id text PRIMARY KEY,
    driver_id text NOT NULL REFERENCES drivers(driver_id),
    shipment_id text REFERENCES shipments(shipment_id),
    opened_at timestamptz NOT NULL,
    closed_at timestamptz,
    thread_status text NOT NULL
        CHECK (thread_status IN ('OPEN','WAITING_FOR_DRIVER','WAITING_FOR_WAREHOUSE','RESOLVED','ESCALATED','CLOSED')),
    thread_intent text NOT NULL
        CHECK (thread_intent IN ('REPORT_DELAY','ASK_SLOT_OPTIONS','CHECK_STATUS','EARLY_ARRIVAL','GENERAL_QUESTION','UNKNOWN'))
)""",
    """
CREATE TABLE chat_messages (
    chat_message_id text PRIMARY KEY,
    thread_id text NOT NULL REFERENCES chat_threads(thread_id),
    sender_type text NOT NULL
        CHECK (sender_type IN ('DRIVER','AGENT','OPERATIONS','WAREHOUSE','SYSTEM')),
    sender_reference text,
    message_text text NOT NULL,
    message_ts timestamptz NOT NULL,
    external_message_id text,
    is_duplicate boolean NOT NULL DEFAULT false,
    parsed_intent text,
    extracted_eta_ts timestamptz,
    requires_human_review boolean NOT NULL DEFAULT false
)""",
    """
CREATE TABLE driver_exceptions (
    exception_id text PRIMARY KEY,
    shipment_id text REFERENCES shipments(shipment_id),
    driver_id text NOT NULL REFERENCES drivers(driver_id),
    thread_id text NOT NULL REFERENCES chat_threads(thread_id),
    exception_type text NOT NULL
        CHECK (exception_type IN ('DELAY','BREAKDOWN','TRAFFIC','WEATHER','EARLY_ARRIVAL','DOCK_UNAVAILABLE','UNKNOWN')),
    reported_at timestamptz NOT NULL,
    reported_delay_min integer CHECK (reported_delay_min IS NULL OR reported_delay_min >= 0),
    declared_eta_ts timestamptz,
    earliest_acceptable_ts timestamptz,
    latest_acceptable_ts timestamptz,
    severity_code text NOT NULL DEFAULT 'MEDIUM'
        CHECK (severity_code IN ('LOW','MEDIUM','HIGH','CRITICAL')),
    exception_status text NOT NULL
        CHECK (exception_status IN ('OPEN','NEEDS_INFORMATION','SLOT_OPTIONS_SHARED','WAITING_CONFIRMATION','RESOLVED','ESCALATED','DUPLICATE','CANCELLED')),
    description text NOT NULL,
    dedupe_key text
)""",
    """
CREATE TABLE operational_messages (
    operational_message_id text PRIMARY KEY,
    shipment_id text NOT NULL REFERENCES shipments(shipment_id),
    appointment_id text REFERENCES appointments(appointment_id),
    channel text NOT NULL CHECK (channel IN ('EMAIL','SMS','WHATSAPP','INTERNAL')),
    sender_address text NOT NULL,
    recipient_address text NOT NULL,
    subject text,
    message_body text NOT NULL,
    sent_at timestamptz NOT NULL,
    delivery_status text NOT NULL
        CHECK (delivery_status IN ('QUEUED','SENT','DELIVERED','FAILED','REPLIED')),
    reply_to_message_id text REFERENCES operational_messages(operational_message_id)
)""",
    """
CREATE UNIQUE INDEX ux_active_appointment_per_slot
ON appointments(slot_id)
WHERE appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')""",
    """
CREATE UNIQUE INDEX ux_current_active_appointment_per_shipment
ON appointments(shipment_id)
WHERE is_current
  AND appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')""",
    "CREATE INDEX ix_shipments_destination_status ON shipments(destination_facility_id, current_status)",
    "CREATE INDEX ix_eta_updates_shipment_created ON eta_updates(shipment_id, created_at DESC)",
    "CREATE INDEX ix_slots_facility_time ON appointment_slots(facility_id, slot_start_ts, slot_end_ts)",
    "CREATE INDEX ix_chat_messages_thread_time ON chat_messages(thread_id, message_ts)",
    "CREATE INDEX ix_exceptions_status_time ON driver_exceptions(exception_status, reported_at)",
    """
CREATE VIEW v_latest_eta AS
WITH ranked AS (
    SELECT
        e.*,
        ROW_NUMBER() OVER (PARTITION BY shipment_id ORDER BY created_at DESC, eta_update_id DESC) AS rn
    FROM eta_updates e
)
SELECT
    s.shipment_id,
    s.original_eta_ts,
    COALESCE(r.declared_eta_ts, s.latest_eta_ts, s.original_eta_ts) AS effective_eta_ts,
    COALESCE(r.source_type, 'ORIGINAL_PLAN') AS eta_source,
    COALESCE(r.confidence_code, 'HIGH') AS eta_confidence,
    r.delay_reason_code,
    r.note AS eta_note,
    r.created_at AS eta_updated_at
FROM shipments s
LEFT JOIN ranked r ON r.shipment_id = s.shipment_id AND r.rn = 1""",
    """
CREATE VIEW v_slot_availability AS
SELECT
    sl.slot_id,
    sl.facility_id,
    d.dock_code,
    d.dock_type,
    d.supports_refrigerated,
    d.max_vehicle_weight_kg,
    sl.slot_start_ts,
    sl.slot_end_ts,
    CASE
        WHEN sl.slot_status <> 'OPEN' THEN sl.slot_status
        WHEN a.appointment_id IS NOT NULL THEN 'OCCUPIED'
        ELSE 'AVAILABLE'
    END AS availability_status,
    a.appointment_id,
    a.shipment_id,
    a.appointment_status
FROM appointment_slots sl
JOIN docks d ON d.dock_id = sl.dock_id
LEFT JOIN appointments a
    ON a.slot_id = sl.slot_id
   AND a.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')""",
    """
CREATE VIEW v_inbound_operational_state AS
SELECT
    s.shipment_id,
    s.driver_id,
    s.vehicle_id,
    s.destination_facility_id,
    s.priority_code,
    s.required_dock_type,
    s.temperature_control_required,
    s.load_weight_kg,
    s.expected_unload_min,
    s.current_status,
    le.effective_eta_ts,
    le.eta_source,
    le.eta_confidence,
    ap.appointment_id,
    sl.slot_id,
    sl.slot_start_ts,
    sl.slot_end_ts,
    d.dock_code AS planned_dock_code,
    fc.gate_in_ts,
    fc.queue_state,
    fc.queue_position,
    ad.dock_code AS actual_dock_code
FROM shipments s
JOIN v_latest_eta le ON le.shipment_id = s.shipment_id
LEFT JOIN appointments ap
    ON ap.shipment_id = s.shipment_id
   AND ap.is_current
   AND ap.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
LEFT JOIN appointment_slots sl ON sl.slot_id = ap.slot_id
LEFT JOIN docks d ON d.dock_id = sl.dock_id
LEFT JOIN facility_checkins fc ON fc.shipment_id = s.shipment_id
LEFT JOIN docks ad ON ad.dock_id = fc.actual_dock_id""",
    """
CREATE VIEW v_current_facility_queue AS
SELECT
    fc.facility_id,
    fc.shipment_id,
    s.driver_id,
    s.vehicle_id,
    s.priority_code,
    fc.gate_in_ts,
    fc.arrival_state,
    fc.queue_state,
    fc.queue_position,
    le.effective_eta_ts,
    s.expected_unload_min,
    s.required_dock_type
FROM facility_checkins fc
JOIN shipments s ON s.shipment_id = fc.shipment_id
JOIN v_latest_eta le ON le.shipment_id = s.shipment_id
WHERE fc.queue_state IN ('WAITING_EARLY','WAITING_LATE','WAITING_DOCK_UNAVAILABLE','CALLED_TO_DOCK')""",
]

VIEWS = ["v_current_facility_queue", "v_inbound_operational_state", "v_slot_availability", "v_latest_eta"]
TABLES = [
    "operational_messages", "driver_exceptions", "chat_messages", "chat_threads", "facility_checkins",
    "dock_status_events", "appointments", "appointment_slots", "eta_updates", "shipments", "facility_rules",
    "facility_contacts", "docks", "vehicles", "drivers", "facilities", "vehicle_types", "carriers",
]


def upgrade() -> None:
    for stmt in UPGRADE_SQL:
        op.execute(stmt)


def downgrade() -> None:
    for v in VIEWS:
        op.execute(f"DROP VIEW IF EXISTS {v}")
    for t in TABLES:
        op.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
