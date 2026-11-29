"""B5: ops alerts for the board, sweeper bookkeeping columns.

* ops_alerts: board alerts raised (and cleared) by the sweeper. `dedupe_key` is unique: one open alert per
  condition. When an alert clears, its key is renamed ('<key>#cleared:<id>'), so the same condition can raise a
  new alert later. `details` holds structured codes and numbers only (no free text, no personal data).
* cancel_confirmations.expired_at: set by the sweeper when an unused cancel prompt times out.
* waitlist_entries: reason_code (why an entry ended), ended_at, accepted_claim_id (the HELD booking an accepted
  offer produced), plus a FIFO index per window.

Downgrade drops the table and the columns (their data is lost).
"""
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

ALERT_TYPES = (
    "NOT_AT_GATE", "LONG_YARD_WAIT", "UNLOAD_OVERRUN", "NEXT_BOOKING_AT_RISK", "GATE_OUT_MISSING",
    "DRIVER_REPORT_NOT_RECORDED", "DRIVER_STAFF_TIME_GAP", "PICKUP_OVERDUE", "BOOKING_UNFIT",
)
_TYPES_SQL = ",".join(f"'{t}'" for t in ALERT_TYPES)

UPGRADE_SQL = [
    f"""
CREATE TABLE ops_alerts (
    alert_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alert_type text NOT NULL CHECK (alert_type IN ({_TYPES_SQL})),
    shipment_id text REFERENCES shipments(shipment_id),
    facility_id text NOT NULL REFERENCES facilities(facility_id),
    dock_id text REFERENCES docks(dock_id),
    raised_at timestamptz NOT NULL,
    cleared_at timestamptz,
    details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    dedupe_key text NOT NULL UNIQUE,
    CHECK (cleared_at IS NULL OR cleared_at >= raised_at)
)""",
    "CREATE INDEX ix_ops_alerts_open ON ops_alerts(alert_type, raised_at) WHERE cleared_at IS NULL",
    "CREATE INDEX ix_ops_alerts_shipment ON ops_alerts(shipment_id)",
    "ALTER TABLE cancel_confirmations ADD COLUMN expired_at timestamptz",
    "ALTER TABLE waitlist_entries ADD COLUMN reason_code text",
    "ALTER TABLE waitlist_entries ADD COLUMN ended_at timestamptz",
    "ALTER TABLE waitlist_entries ADD COLUMN accepted_claim_id uuid REFERENCES capacity_claims(claim_id)",
    "CREATE INDEX ix_waitlist_window_fifo ON waitlist_entries(facility_id, window_start, joined_at, id) "
    "WHERE status IN ('WAITING','OFFERED')",
]

DOWNGRADE_SQL = [
    "DROP INDEX IF EXISTS ix_waitlist_window_fifo",
    "ALTER TABLE waitlist_entries DROP COLUMN accepted_claim_id, DROP COLUMN ended_at, DROP COLUMN reason_code",
    "ALTER TABLE cancel_confirmations DROP COLUMN expired_at",
    "DROP TABLE IF EXISTS ops_alerts",
]


def upgrade() -> None:
    for stmt in UPGRADE_SQL:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWNGRADE_SQL:
        op.execute(stmt)
