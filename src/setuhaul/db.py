"""Engine factory, transaction helper and DB error helpers (SQLAlchemy 2.0 Core, psycopg 3)."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import Connection, Engine, create_engine
from sqlalchemy.exc import DBAPIError

from setuhaul.config import get_settings

UNIQUE_VIOLATION = "23505"
FOREIGN_KEY_VIOLATION = "23503"
CHECK_VIOLATION = "23514"
EXCLUSION_VIOLATION = "23P01"


def make_engine(url: str | None = None, **kwargs) -> Engine:
    s = get_settings()
    options = {
        "pool_size": s.db_pool_size,
        "max_overflow": s.db_max_overflow,
        "pool_pre_ping": s.db_pool_pre_ping,
    }
    options.update(kwargs)
    return create_engine(url or s.database_url, **options)


@contextmanager
def transaction(engine: Engine) -> Iterator[Connection]:
    """One DB transaction: commit on success, roll back on any exception."""
    with engine.begin() as conn:
        yield conn


def sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", exc)
    return getattr(orig, "sqlstate", None)


def constraint_name(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", exc)
    diag = getattr(orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def is_unique_violation(exc: BaseException, constraint: str | None = None) -> bool:
    """True only for SQLSTATE 23505 (and, if given, that constraint/index name).
    Callers must branch on this, never on IntegrityError alone."""
    if not isinstance(exc, DBAPIError) and not hasattr(exc, "sqlstate"):
        return False
    if sqlstate(exc) != UNIQUE_VIOLATION:
        return False
    return constraint is None or constraint_name(exc) == constraint
