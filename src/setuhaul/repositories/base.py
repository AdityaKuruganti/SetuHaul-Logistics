"""Generic reflected-table repository (SQLAlchemy Core). Plain data access, no rules."""
from __future__ import annotations

import threading
from typing import Any, Mapping

from sqlalchemy import Connection, MetaData, Table, insert, select

_metadata = MetaData()
_lock = threading.Lock()


class Repository:
    def __init__(self, table_name: str):
        self.table_name = table_name

    def _table(self, conn: Connection) -> Table:
        with _lock:  # reflection mutates shared MetaData: serialise it
            table = _metadata.tables.get(self.table_name)
            if table is None:
                table = Table(self.table_name, _metadata, autoload_with=conn)
            return table

    def insert(self, conn: Connection, values: Mapping[str, Any]) -> dict[str, Any]:
        table = self._table(conn)
        row = conn.execute(insert(table).values(**values).returning(*table.c)).mappings().one()
        return dict(row)

    def get(self, conn: Connection, **where: Any) -> dict[str, Any] | None:
        if not where:
            raise ValueError("get() needs at least one filter")
        table = self._table(conn)
        stmt = select(table)
        for column, value in where.items():
            stmt = stmt.where(table.c[column] == value)
        row = conn.execute(stmt.limit(1)).mappings().first()
        return dict(row) if row else None

    def list(self, conn: Connection, *, order_by: str | None = None, limit: int | None = None,
             **where: Any) -> list[dict[str, Any]]:
        table = self._table(conn)
        stmt = select(table)
        for column, value in where.items():
            stmt = stmt.where(table.c[column] == value)
        if order_by:
            stmt = stmt.order_by(table.c[order_by])
        if limit:
            stmt = stmt.limit(limit)
        return [dict(r) for r in conn.execute(stmt).mappings()]
