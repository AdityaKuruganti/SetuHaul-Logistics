"""A shipment gets exactly ONE tracking id, ever (user decision 2026-11-27, Q14 amendment).

* Replaces the partial unique index (one ACTIVE id per shipment) with a full unique index on `shipment_id`, so two
  concurrent generates can never create two rows, and a revoked legacy row still blocks a second one.
* Existing duplicates (from the old regenerate) are resolved without failing: per shipment keep the active row, else
  the most recent one; the other rows are all revoked (they already resolved to nothing) and are deleted.
  Their hashes and ciphertexts are lost; downgrade cannot restore them.
"""
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        DELETE FROM order_tracking_ids t USING (
            SELECT DISTINCT ON (shipment_id) shipment_id, ctid::text AS keep_ctid FROM order_tracking_ids
            ORDER BY shipment_id, (revoked_at IS NULL) DESC, created_at DESC, ctid::text DESC
        ) k WHERE t.shipment_id = k.shipment_id AND t.ctid::text <> k.keep_ctid
    """)
    op.execute("DROP INDEX IF EXISTS ux_order_tracking_active")
    op.execute("CREATE UNIQUE INDEX ux_order_tracking_one_per_shipment ON order_tracking_ids(shipment_id)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ux_order_tracking_one_per_shipment")
    op.execute("CREATE UNIQUE INDEX ux_order_tracking_active ON order_tracking_ids(shipment_id) WHERE revoked_at IS NULL")
