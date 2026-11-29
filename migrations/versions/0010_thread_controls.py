"""B9: per-thread takeover flag. The graph reads it; the ops console (B10) sets it.

Downgrade drops the table (takeover history is lost).
"""
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE thread_controls (
    thread_id text PRIMARY KEY REFERENCES chat_threads(thread_id),
    takeover boolean NOT NULL DEFAULT false,
    taken_by text,
    taken_at timestamptz,
    released_at timestamptz
)""")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS thread_controls")
