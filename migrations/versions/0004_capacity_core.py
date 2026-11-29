"""B4: capacity core.

* idempotency_keys: one row per processed write request (key, operation, request hash, stored response).
  Same key + same request replays the stored response; same key + different request is refused.
* cancel_confirmations: single-use, time-boxed cancel tokens bound to a claim and an actor.
* capacity_claims.replaces_claim_id: link from a rebook claim to the claim it will replace on confirm.

Downgrade drops the two tables and the column (their data is lost).
"""
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

UPGRADE_SQL = [
    """
CREATE TABLE idempotency_keys (
    key text PRIMARY KEY,
    operation text NOT NULL,
    request_hash text NOT NULL,
    response jsonb NOT NULL,
    created_at timestamptz NOT NULL
)""",
    "ALTER TABLE capacity_claims ADD COLUMN replaces_claim_id uuid REFERENCES capacity_claims(claim_id)",
    "CREATE INDEX ix_capacity_claims_replaces ON capacity_claims(replaces_claim_id) WHERE replaces_claim_id IS NOT NULL",
    "CREATE INDEX ix_capacity_claims_shipment ON capacity_claims(shipment_id)",
    """
CREATE TABLE cancel_confirmations (
    token text PRIMARY KEY,
    claim_id uuid NOT NULL REFERENCES capacity_claims(claim_id),
    shipment_id text NOT NULL REFERENCES shipments(shipment_id),
    actor_ref text NOT NULL,
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    used_at timestamptz,
    CHECK (expires_at > created_at)
)""",
    "CREATE INDEX ix_cancel_confirmations_claim ON cancel_confirmations(claim_id)",
]

DOWNGRADE_SQL = [
    "DROP TABLE IF EXISTS cancel_confirmations",
    "DROP INDEX IF EXISTS ix_capacity_claims_shipment",
    "DROP INDEX IF EXISTS ix_capacity_claims_replaces",
    "ALTER TABLE capacity_claims DROP COLUMN replaces_claim_id",
    "DROP TABLE IF EXISTS idempotency_keys",
]


def upgrade() -> None:
    for stmt in UPGRADE_SQL:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWNGRADE_SQL:
        op.execute(stmt)
