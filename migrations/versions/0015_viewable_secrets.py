"""Ops can view the current handover code and tracking id again (user decision 2026-11-27).

* shipment_access_codes.code_cipher / order_tracking_ids.id_cipher: the value encrypted with Fernet
  (`auth/secretbox.py`), next to the existing hash. Sign-in and portal lookup keep using the hash only. NULL on rows
  issued before this migration: they stay valid and the UI shows "regenerate to view".

Downgrade drops the two columns (the ciphertexts are lost; the hashes keep working).
"""
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE shipment_access_codes ADD COLUMN code_cipher text")
    op.execute("ALTER TABLE order_tracking_ids ADD COLUMN id_cipher text")


def downgrade() -> None:
    op.execute("ALTER TABLE order_tracking_ids DROP COLUMN IF EXISTS id_cipher")
    op.execute("ALTER TABLE shipment_access_codes DROP COLUMN IF EXISTS code_cipher")
