"""B10: driver channel tables.

* message_intake: idempotency guard for driver messages. `message_id` is UNIQUE (the server-side id derived from the
  driver and the client's message id), so a redelivered message is not processed twice. `chat_messages` itself gets
  no unique index (the seed holds duplicate messages).
* shipment_access_codes: the handover code of a shipment, stored hashed (salted PBKDF2). One active (not revoked)
  code per shipment; regenerating revokes the old one. `expires_at` is optional: validity also ends at delivery +
  grace, computed from the gate-out record when the code is used.
* handover_attempts: failed / successful sign-in attempts per shipment (code) and per client, for the lockout.
* portal_sessions: server-side sessions of portal users (DRIVER now, CUSTOMER later), same pattern as ops_sessions.

Downgrade drops the four tables (their data is lost).
"""
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

UPGRADE_SQL = [
    """
CREATE TABLE message_intake (
    intake_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    message_id text NOT NULL UNIQUE,
    thread_id text NOT NULL REFERENCES chat_threads(thread_id),
    driver_id text NOT NULL REFERENCES drivers(driver_id),
    client_message_id text NOT NULL,
    chat_message_id text,
    status text NOT NULL DEFAULT 'RECEIVED' CHECK (status IN ('RECEIVED','PROCESSING','DONE','FAILED')),
    reply_message_id text,
    received_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
)""",
    "CREATE INDEX ix_message_intake_thread ON message_intake(thread_id, intake_id)",
    "CREATE INDEX ix_message_intake_driver_time ON message_intake(driver_id, received_at)",
    """
CREATE TABLE shipment_access_codes (
    code_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shipment_id text NOT NULL REFERENCES shipments(shipment_id),
    code_hash text NOT NULL,
    issued_at timestamptz NOT NULL,
    issued_by text,
    revoked_at timestamptz,
    expires_at timestamptz,
    failed_attempts integer NOT NULL DEFAULT 0,
    last_attempt_at timestamptz
)""",
    "CREATE UNIQUE INDEX ux_access_code_active ON shipment_access_codes(shipment_id) WHERE revoked_at IS NULL",
    """
CREATE TABLE handover_attempts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_ip text NOT NULL,
    shipment_id text,
    attempted_at timestamptz NOT NULL,
    succeeded boolean NOT NULL
)""",
    "CREATE INDEX ix_handover_attempts_client ON handover_attempts(client_ip, attempted_at)",
    "CREATE INDEX ix_handover_attempts_shipment ON handover_attempts(shipment_id, attempted_at)",
    """
CREATE TABLE portal_sessions (
    session_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    subject_type text NOT NULL CHECK (subject_type IN ('DRIVER','CUSTOMER')),
    subject_id text NOT NULL,
    shipment_id text REFERENCES shipments(shipment_id),
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    CHECK (expires_at > created_at),
    CHECK (subject_type <> 'DRIVER' OR shipment_id IS NOT NULL)
)""",
    "CREATE INDEX ix_portal_sessions_subject ON portal_sessions(subject_type, subject_id)",
]

DOWNGRADE_SQL = ["DROP TABLE IF EXISTS portal_sessions", "DROP TABLE IF EXISTS handover_attempts",
                 "DROP TABLE IF EXISTS shipment_access_codes", "DROP TABLE IF EXISTS message_intake"]


def upgrade() -> None:
    for stmt in UPGRADE_SQL:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWNGRADE_SQL:
        op.execute(stmt)
