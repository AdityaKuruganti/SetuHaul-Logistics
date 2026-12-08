"""chat_message_options: the numbered windows an agent reply offered (code-owned, no message text, no personal data)."""
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE chat_message_options (
            message_id   text        NOT NULL REFERENCES chat_messages(chat_message_id),
            n            integer     NOT NULL CHECK (n >= 1),
            option_id    text        NOT NULL,
            dock_code    text,
            window_start timestamptz NOT NULL,
            window_end   timestamptz NOT NULL,
            slot_count   integer     NOT NULL,
            timezone     text        NOT NULL DEFAULT 'Asia/Kolkata',
            PRIMARY KEY (message_id, n)
        )""")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS chat_message_options")
