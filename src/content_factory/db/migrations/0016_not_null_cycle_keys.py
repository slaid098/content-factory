"""Mandatory cycle keys and flow state timestamp.

SQLite allows ``NULL`` inside a composite primary key and cannot tighten a
column constraint in place, so ``supplier_cycle_queries`` is rebuilt with the
same columns and an explicit ``NOT NULL`` on every key. ``flow_state`` is
rebuilt for the same reason: ``updated_at`` is read as a datetime, so a row
without it must not exist. PostgreSQL only needs a backfill of the timestamp
and the constraints, because its primary key already rejects ``NULL``.

A cycle query with a ``NULL`` key cannot be copied into a strict table, so the
migration stops with a clear error instead of dropping such rows. The rebuild
keeps every column and recreates the lookup index of migration ``0013``; the
migration is safe on an empty database, on a populated one and on a repeated
apply.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from content_factory.db.errors import DatabaseError

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0016"

_CYCLE_KEY_COLUMNS = ("cycle_id", "language", "query")

_NULL_CYCLE_KEYS = """
SELECT COUNT(*) FROM supplier_cycle_queries
WHERE cycle_id IS NULL OR language IS NULL OR query IS NULL
"""

_FILL_UPDATED_AT = """
UPDATE flow_state SET updated_at = ? WHERE updated_at IS NULL
"""

_CYCLE_QUERIES_NEW = """
CREATE TABLE supplier_cycle_queries_new (
    cycle_id INTEGER NOT NULL,
    language TEXT NOT NULL,
    query TEXT NOT NULL,
    position INTEGER,
    started_at TEXT,
    finished_at TEXT,
    links INTEGER DEFAULT 0,
    dups INTEGER DEFAULT 0,
    stored INTEGER DEFAULT 0,
    browser_seconds REAL DEFAULT 0,
    stop_reason TEXT,
    PRIMARY KEY (cycle_id, language, query)
)
"""

_COPY_CYCLE_QUERIES = """
INSERT INTO supplier_cycle_queries_new (
    cycle_id, language, query, position, started_at, finished_at,
    links, dups, stored, browser_seconds, stop_reason
)
SELECT
    cycle_id, language, query, position, started_at, finished_at,
    links, dups, stored, browser_seconds, stop_reason
FROM supplier_cycle_queries
"""

_CYCLE_QUERIES_INDEX = """
CREATE INDEX IF NOT EXISTS idx_supplier_cycle_queries_lookup
ON supplier_cycle_queries(language, query, finished_at)
"""

_FLOW_STATE_NEW = """
CREATE TABLE flow_state_new (
    flow TEXT PRIMARY KEY,
    paused_until TEXT,
    pause_reason TEXT,
    last_success_at TEXT,
    empty_streak INTEGER DEFAULT 0,
    updated_at TEXT NOT NULL
)
"""

_COPY_FLOW_STATE = """
INSERT INTO flow_state_new (
    flow, paused_until, pause_reason, last_success_at, empty_streak, updated_at
)
SELECT flow, paused_until, pause_reason, last_success_at, empty_streak, updated_at
FROM flow_state
"""


def apply(connection: Connection) -> None:
    """Make the cycle keys and the flow state timestamp mandatory.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.

    Raises:
        DatabaseError: A cycle query row has ``NULL`` in its key; the
            migration never removes such rows silently.
    """
    if connection.dialect == "postgres":
        _apply_postgres(connection)
    else:
        _apply_sqlite(connection)


def _apply_sqlite(connection: Connection) -> None:
    """Rebuild both tables with the stricter column constraints."""
    if connection.has_table("supplier_cycle_queries"):
        _reject_null_cycle_keys(connection)
        connection.execute(_CYCLE_QUERIES_NEW)
        connection.execute(_COPY_CYCLE_QUERIES)
        connection.execute("DROP TABLE supplier_cycle_queries")
        connection.execute(
            "ALTER TABLE supplier_cycle_queries_new RENAME TO supplier_cycle_queries"
        )
        connection.execute(_CYCLE_QUERIES_INDEX)
    if connection.has_table("flow_state"):
        _fill_null_updated_at(connection)
        connection.execute(_FLOW_STATE_NEW)
        connection.execute(_COPY_FLOW_STATE)
        connection.execute("DROP TABLE flow_state")
        connection.execute("ALTER TABLE flow_state_new RENAME TO flow_state")


def _apply_postgres(connection: Connection) -> None:
    """Backfill the timestamp and tighten the existing columns."""
    if connection.has_table("supplier_cycle_queries"):
        _reject_null_cycle_keys(connection)
        for column in _CYCLE_KEY_COLUMNS:
            connection.execute(
                f"ALTER TABLE supplier_cycle_queries ALTER COLUMN {column} SET NOT NULL"
            )
    if connection.has_table("flow_state"):
        _fill_null_updated_at(connection)
        connection.execute("ALTER TABLE flow_state ALTER COLUMN updated_at SET NOT NULL")


def _reject_null_cycle_keys(connection: Connection) -> None:
    """Raise before any change when a cycle query key holds ``NULL``."""
    row = connection.execute(_NULL_CYCLE_KEYS).fetchone()
    count = 0 if row is None else int(row[0])
    if count:
        raise DatabaseError(
            "миграция 0016: в supplier_cycle_queries есть строки "
            f"с NULL в ключе (cycle_id, language, query): {count}; "
            "исправьте или удалите их вручную"
        )


def _fill_null_updated_at(connection: Connection) -> None:
    """Give legacy flow state rows the migration time as their timestamp."""
    connection.execute(_FILL_UPDATED_AT, (datetime.now(UTC).isoformat(),))


__all__ = ["VERSION", "apply"]
