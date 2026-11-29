"""Tombstones for deleted shipments (ops console "Delete shipment", OPS_LEAD only).

A hard-deleted shipment leaves one row here so the seed loader (which runs on every `docker compose up`) does not
bring a deleted seed shipment back. An explicit planning import of the same id is a deliberate re-create and removes
the tombstone. No message text or personal data: id, time, actor reference, written reason.
"""
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE deleted_shipments (
            shipment_id text PRIMARY KEY,
            deleted_at timestamptz NOT NULL,
            deleted_by text NOT NULL,
            reason text NOT NULL
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS deleted_shipments")
