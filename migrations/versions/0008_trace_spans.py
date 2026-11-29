"""B14a: request tracing + cost.

* trace_spans: one row per finished span (written by the DB span exporter). Attributes are allow-listed tokens and
  numbers only. `self_ms` = duration minus the children's durations. Kept `trace_retention_days`.
* usage_events.request_id / span_id: the exact request and span a usage row belongs to (nullable: rows written
  outside a request have none).
* usage_events stays append-only EXCEPT for the retention job: DELETE is allowed only inside a transaction that set
  `setuhaul.retention = 'on'` (usage_retention_months). UPDATE and TRUNCATE stay forbidden.
* ops_alerts: two budget alert types; facility_id becomes optional (the daily LLM budget has no facility).

Downgrade drops the table and columns (span data is lost) and removes budget alerts.
"""
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

NEW_ALERTS = ("BUDGET_DAILY_LLM", "ORDER_COST_HIGH")
OLD_ALERTS = (
    "NOT_AT_GATE", "LONG_YARD_WAIT", "UNLOAD_OVERRUN", "NEXT_BOOKING_AT_RISK", "GATE_OUT_MISSING",
    "DRIVER_REPORT_NOT_RECORDED", "DRIVER_STAFF_TIME_GAP", "PICKUP_OVERDUE", "BOOKING_UNFIT",
)


def _in(values) -> str:
    return ",".join(f"'{v}'" for v in values)


UPGRADE_SQL = [
    """
CREATE TABLE trace_spans (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trace_id text NOT NULL,
    span_id text NOT NULL,
    parent_span_id text,
    request_id text,
    kind text,
    trace_key text NOT NULL DEFAULT 'none',
    thread_id text,
    component text NOT NULL,
    operation text NOT NULL,
    name text NOT NULL,
    category text NOT NULL CHECK (category IN ('app','db','llm','tool','wait')),
    started_at timestamptz NOT NULL,
    duration_ms numeric(14,3) NOT NULL CHECK (duration_ms >= 0),
    self_ms numeric(14,3) NOT NULL CHECK (self_ms >= 0),
    status text NOT NULL CHECK (status IN ('OK','ERROR')),
    error_type text,
    is_root boolean NOT NULL DEFAULT false,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT uq_trace_spans UNIQUE (trace_id, span_id)
)""",
    "CREATE INDEX ix_trace_spans_request ON trace_spans(request_id, started_at)",
    "CREATE INDEX ix_trace_spans_key ON trace_spans(trace_key, started_at)",
    "CREATE INDEX ix_trace_spans_started ON trace_spans(started_at)",
    "CREATE INDEX ix_trace_spans_thread ON trace_spans(thread_id) WHERE thread_id IS NOT NULL",
    "CREATE INDEX ix_trace_spans_roots ON trace_spans(started_at) WHERE is_root",
    "ALTER TABLE usage_events ADD COLUMN request_id text, ADD COLUMN span_id text",
    "CREATE INDEX ix_usage_events_request ON usage_events(request_id) WHERE request_id IS NOT NULL",
    "DROP TRIGGER usage_events_append_only ON usage_events",
    """
CREATE FUNCTION usage_events_delete_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF current_setting('setuhaul.retention', true) = 'on' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'DELETE on usage_events is not allowed: table is append-only'
        USING ERRCODE = 'integrity_constraint_violation';
END;
$$""",
    """
CREATE TRIGGER usage_events_no_update BEFORE UPDATE ON usage_events
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation()""",
    """
CREATE TRIGGER usage_events_no_delete BEFORE DELETE ON usage_events
    FOR EACH ROW EXECUTE FUNCTION usage_events_delete_guard()""",
    "ALTER TABLE ops_alerts DROP CONSTRAINT ops_alerts_alert_type_check",
    f"ALTER TABLE ops_alerts ADD CONSTRAINT ops_alerts_alert_type_check "
    f"CHECK (alert_type IN ({_in(OLD_ALERTS + NEW_ALERTS)}))",
    "ALTER TABLE ops_alerts ALTER COLUMN facility_id DROP NOT NULL",
]

DOWNGRADE_SQL = [
    f"DELETE FROM ops_alerts WHERE alert_type IN ({_in(NEW_ALERTS)}) OR facility_id IS NULL",
    "ALTER TABLE ops_alerts ALTER COLUMN facility_id SET NOT NULL",
    "ALTER TABLE ops_alerts DROP CONSTRAINT ops_alerts_alert_type_check",
    f"ALTER TABLE ops_alerts ADD CONSTRAINT ops_alerts_alert_type_check CHECK (alert_type IN ({_in(OLD_ALERTS)}))",
    "DROP TRIGGER usage_events_no_delete ON usage_events",
    "DROP TRIGGER usage_events_no_update ON usage_events",
    "DROP FUNCTION usage_events_delete_guard()",
    """
CREATE TRIGGER usage_events_append_only BEFORE UPDATE OR DELETE ON usage_events
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation()""",
    "DROP INDEX IF EXISTS ix_usage_events_request",
    "ALTER TABLE usage_events DROP COLUMN span_id, DROP COLUMN request_id",
    "DROP TABLE IF EXISTS trace_spans",
]


def upgrade() -> None:
    for stmt in UPGRADE_SQL:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWNGRADE_SQL:
        op.execute(stmt)
