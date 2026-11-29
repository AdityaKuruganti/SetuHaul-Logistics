"""B2: orders and pickups.

* shipments: drop NOT NULL on carrier_id, driver_id, vehicle_id, load_weight_kg, required_dock_type,
  temperature_control_required, expected_unload_min (open question Q3: an order from planning can arrive
  before dispatch assigns a driver and truck, and with load details missing; the order checks flag it).
  Names, CHECKs and FKs are kept. required_dock_type loses its DEFAULT 'ANY' so a missing value stays NULL.
  priority_code stays NOT NULL (missing in the feed -> NORMAL + PRIORITY_DEFAULTED flag in order_checks).
* order_import_rejections: feed rows that could not be written (missing / duplicate order id, ...).
* shipments: unique index on upper(btrim(order_reference)) (closes the case-variant duplicate race).
* pickup_events: outcome + conflict_escalation_id, and a partial unique index so a shipment has at most
  one ACCEPTED pickup event (safety net behind the row lock in the pickup service).

Downgrade reverses exactly. It FAILS if any shipment row holds NULL in a restored NOT NULL column
(order not yet assigned / load details missing): fix or delete those rows first.
It also drops order_import_rejections and the new pickup_events columns, losing their data.
"""
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

NULLABLE_COLUMNS = [
    "carrier_id", "driver_id", "vehicle_id", "load_weight_kg", "required_dock_type",
    "temperature_control_required", "expected_unload_min",
]

UPGRADE_SQL = [
    *[f"ALTER TABLE shipments ALTER COLUMN {c} DROP NOT NULL" for c in NULLABLE_COLUMNS],
    "ALTER TABLE shipments ALTER COLUMN required_dock_type DROP DEFAULT",
    """
CREATE TABLE order_import_rejections (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    received_at timestamptz NOT NULL,
    feed text NOT NULL CHECK (feed IN ('PLANNING','CARRIER')),
    shipment_id text,
    order_reference text,
    reason text NOT NULL,
    payload jsonb NOT NULL
)""",
    "CREATE INDEX ix_order_import_rejections_shipment ON order_import_rejections(shipment_id)",
    """
ALTER TABLE pickup_events
    ADD COLUMN outcome text NOT NULL DEFAULT 'ACCEPTED'
        CONSTRAINT ck_pickup_outcome CHECK (outcome IN ('ACCEPTED','CORROBORATED','CONFLICT','ORDER_MISMATCH')),
    ADD COLUMN conflict_escalation_id text REFERENCES escalations(escalation_id)""",
    # order ids are unique after trimming and ignoring case (the importer maps a 23505 on this to ORDER_ID_DUPLICATE)
    "CREATE UNIQUE INDEX ux_shipments_order_reference_norm ON shipments (upper(btrim(order_reference)))",
    "CREATE UNIQUE INDEX ux_pickup_one_accepted_per_shipment ON pickup_events(shipment_id) WHERE outcome = 'ACCEPTED'",
]

DOWNGRADE_SQL = [
    "DROP INDEX IF EXISTS ux_shipments_order_reference_norm",
    "DROP INDEX IF EXISTS ux_pickup_one_accepted_per_shipment",
    "ALTER TABLE pickup_events DROP COLUMN conflict_escalation_id, DROP COLUMN outcome",
    "DROP TABLE IF EXISTS order_import_rejections",
    "ALTER TABLE shipments ALTER COLUMN required_dock_type SET DEFAULT 'ANY'",
    *[f"ALTER TABLE shipments ALTER COLUMN {c} SET NOT NULL" for c in NULLABLE_COLUMNS],
]


def upgrade() -> None:
    for stmt in UPGRADE_SQL:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWNGRADE_SQL:
        op.execute(stmt)
