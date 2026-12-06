"""price_book: mark estimated prices (assumed rates) and keep a note per price row."""
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE price_book ADD COLUMN is_estimate boolean NOT NULL DEFAULT false")
    op.execute("ALTER TABLE price_book ADD COLUMN note text")


def downgrade() -> None:
    op.execute("ALTER TABLE price_book DROP COLUMN IF EXISTS note")
    op.execute("ALTER TABLE price_book DROP COLUMN IF EXISTS is_estimate")
