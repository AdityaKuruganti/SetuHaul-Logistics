"""B7 review fixes: server-side console sessions and sign-in attempts.

* ops_sessions: the signed cookie carries only `session_id`; a session is valid while `revoked_at` is null and
  `expires_at` is in the future, so logout (or deactivating a user) really ends it.
* login_attempts: failed / successful sign-ins per username + client IP, used for the lockout. In the database
  (not in memory) because several app tasks run side by side.

Downgrade drops both tables (their data is lost).
"""
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

UPGRADE_SQL = [
    """
CREATE TABLE ops_sessions (
    session_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id bigint NOT NULL REFERENCES ops_users(user_id),
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    CHECK (expires_at > created_at)
)""",
    "CREATE INDEX ix_ops_sessions_user ON ops_sessions(user_id)",
    """
CREATE TABLE login_attempts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username text NOT NULL,
    client_ip text NOT NULL,
    attempted_at timestamptz NOT NULL,
    succeeded boolean NOT NULL
)""",
    "CREATE INDEX ix_login_attempts_lookup ON login_attempts(username, client_ip, attempted_at)",
]

DOWNGRADE_SQL = ["DROP TABLE IF EXISTS login_attempts", "DROP TABLE IF EXISTS ops_sessions"]


def upgrade() -> None:
    for stmt in UPGRADE_SQL:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWNGRADE_SQL:
        op.execute(stmt)
