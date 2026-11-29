"""B11 notifications: one row per (outbox event, channel, recipient) delivery.

The unique key (outbox_id, channel, recipient_ref) is the exactly-once guard: a recipient already SENT is never sent
again, whatever crashed or ran in parallel. No message text or contact details are stored (recipient_ref is an id).
Downgrade drops the table.
"""
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE notifications (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    outbox_id bigint NOT NULL REFERENCES outbox(id),
    channel text NOT NULL,
    recipient_ref text NOT NULL,
    status text NOT NULL CHECK (status IN ('SENT','FAILED')),
    attempt integer NOT NULL CHECK (attempt >= 1),
    sent_at timestamptz,
    error_code text,
    updated_at timestamptz NOT NULL,
    CONSTRAINT ux_notifications_delivery UNIQUE (outbox_id, channel, recipient_ref)
)""")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS notifications")
