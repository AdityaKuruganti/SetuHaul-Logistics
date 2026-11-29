"""B10 security fixes: per-(client, truck) lockout key and the truck bound to a driver session.

* handover_attempts.truck_key: sha256 prefix of the normalised truck registration (no plain truck number stored).
  Rows with shipment_id NULL are the one-per-request rows (client lockout); rows with a shipment_id are the
  per-candidate failure rows (shipment cap).
* portal_sessions.vehicle_id: the truck the session was opened with; the session ends if the shipment's truck changes.

Downgrade drops both columns.
"""
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE handover_attempts ADD COLUMN truck_key text")
    op.execute("CREATE INDEX ix_handover_attempts_client_truck ON handover_attempts(client_ip, truck_key, attempted_at)")
    op.execute("ALTER TABLE portal_sessions ADD COLUMN vehicle_id text")


def downgrade() -> None:
    op.execute("ALTER TABLE portal_sessions DROP COLUMN IF EXISTS vehicle_id")
    op.execute("DROP INDEX IF EXISTS ix_handover_attempts_client_truck")
    op.execute("ALTER TABLE handover_attempts DROP COLUMN IF EXISTS truck_key")
