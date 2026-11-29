"""B7: ops console users + facility event details.

* ops_users: console accounts. role OPS / OPS_LEAD / STAFF (STAFF belongs to one facility). The password is a
  salted scrypt hash (stdlib), never plain text.
* facility_events.is_unbooked: a gate-in recorded for a truck with no confirmed booking here today (an
  "unexpected truck", escalation E11). Such rows never move a stage.
* facility_events.details: structured facts of the tap (previous shipment status, expected dock, dock reason,
  arrival state, identifying details of an unidentified truck). No driver free text.

Downgrade drops the table and the two columns (their data is lost).
"""
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

UPGRADE_SQL = [
    """
CREATE TABLE ops_users (
    user_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username text NOT NULL,
    display_name text NOT NULL,
    role text NOT NULL CHECK (role IN ('OPS','OPS_LEAD','STAFF')),
    facility_id text REFERENCES facilities(facility_id),
    password_hash text NOT NULL,
    active_flag boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL,
    CONSTRAINT ck_ops_users_staff_facility CHECK (role <> 'STAFF' OR facility_id IS NOT NULL)
)""",
    "CREATE UNIQUE INDEX ux_ops_users_username ON ops_users(lower(username))",
    "ALTER TABLE facility_events ADD COLUMN is_unbooked boolean NOT NULL DEFAULT false",
    "ALTER TABLE facility_events ADD COLUMN details jsonb NOT NULL DEFAULT '{}'::jsonb",
]

DOWNGRADE_SQL = [
    "ALTER TABLE facility_events DROP COLUMN IF EXISTS details",
    "ALTER TABLE facility_events DROP COLUMN IF EXISTS is_unbooked",
    "DROP TABLE IF EXISTS ops_users",
]


def upgrade() -> None:
    for stmt in UPGRADE_SQL:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWNGRADE_SQL:
        op.execute(stmt)
