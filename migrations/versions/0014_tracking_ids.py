"""B13 customer tracking: tracking ids (stored keyed-hashed, one active per shipment) and the lookup rate-limit table.

* order_tracking_ids: `id_hash` is an HMAC of the id, never the id itself. The partial unique index allows one active
  (not revoked) id per shipment; regenerate revokes the old row and inserts a new one in one transaction.
* tracking_lookup_attempts: one row per counted lookup per client (no tracking id, no shipment id).

Downgrade drops both tables.
"""
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE order_tracking_ids (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shipment_id text NOT NULL REFERENCES shipments(shipment_id),
    id_hash text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL,
    revoked_at timestamptz,
    created_by text
)""")
    op.execute("CREATE UNIQUE INDEX ux_order_tracking_active ON order_tracking_ids(shipment_id) WHERE revoked_at IS NULL")
    op.execute("""
CREATE TABLE tracking_lookup_attempts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_ip text NOT NULL,
    attempted_at timestamptz NOT NULL
)""")
    op.execute("CREATE INDEX ix_tracking_lookup_client ON tracking_lookup_attempts(client_ip, attempted_at)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS tracking_lookup_attempts")
    op.execute("DROP TABLE IF EXISTS order_tracking_ids")
