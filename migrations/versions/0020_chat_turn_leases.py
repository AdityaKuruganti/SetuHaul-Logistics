"""chat_turn_leases: a per-conversation lease row replaces session advisory locks held for a whole LLM turn.

No message text, no personal data: a lock key, a random holder token and two timestamps.
"""
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE chat_turn_leases (
            lease_key   text        PRIMARY KEY,
            holder      text        NOT NULL,
            acquired_at timestamptz NOT NULL,
            expires_at  timestamptz NOT NULL
        )""")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS chat_turn_leases")
