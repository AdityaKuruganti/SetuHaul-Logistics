"""SQLAlchemy hook: one `db.<verb>` child span per statement of a request (DB time per request).

Only the statement TYPE (select / insert / update / delete / other) is recorded: never the SQL text or parameters.
No span is made when no recording span is active (background work with no request).
"""
from __future__ import annotations

from sqlalchemy import Engine, event

from setuhaul.tracing import start_detached_span
from setuhaul.traces.exporter import EXPORTING

VERBS = frozenset({"select", "insert", "update", "delete", "with"})
_KEY = "_setuhaul_sql_spans"


def statement_type(statement: str) -> str:
    head = statement.lstrip()[:12].split(None, 1)
    verb = head[0].lower() if head else "other"
    return verb if verb in VERBS else "other"


def _before(conn, cursor, statement, parameters, context, executemany):
    if EXPORTING.get():  # the span exporter's own inserts are not part of any request
        return
    verb = statement_type(statement)
    span = start_detached_span(f"db.{verb}", category="db", **{"db.statement_type": verb})
    if span is not None:
        conn.info.setdefault(_KEY, []).append(span)


def _end(conn, error: bool = False):
    stack = conn.info.get(_KEY)
    if stack:
        span = stack.pop()
        if error:
            span.set_attribute("error", True)
        span.end()


def _after(conn, cursor, statement, parameters, context, executemany):
    _end(conn)


def _error(exception_context):
    conn = getattr(exception_context, "connection", None)
    if conn is not None:
        _end(conn, error=True)


def install_sql_hook(engine: Engine) -> None:
    """Idempotent per engine."""
    if getattr(engine, "_setuhaul_sql_hook", False):
        return
    event.listen(engine, "before_cursor_execute", _before)
    event.listen(engine, "after_cursor_execute", _after)
    event.listen(engine, "handle_error", _error)
    engine._setuhaul_sql_hook = True
