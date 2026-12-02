"""Retention of the supplier database: cleanup stamp and lookup indexes.

``runtime_state.last_cleanup_at`` keeps the moment of the last daily cleanup,
and the indexes keep the retention deletes off a full table scan once the
journal grows. The column is added only when missing and the indexes use
``IF NOT EXISTS``, so the migration is safe on an empty database and on a
populated one, on SQLite and on PostgreSQL.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0014"

_RUNTIME_STATE_COLUMN = "ALTER TABLE runtime_state ADD COLUMN last_cleanup_at TEXT"

_INDEXES = (
    (
        "videos",
        """
        CREATE INDEX IF NOT EXISTS idx_videos_status_updated
        ON videos(status, updated_at)
        """,
    ),
    (
        "downloads",
        """
        CREATE INDEX IF NOT EXISTS idx_downloads_path
        ON downloads(path)
        """,
    ),
    (
        "stock_items",
        """
        CREATE INDEX IF NOT EXISTS idx_stock_items_delivered
        ON stock_items(delivered_at)
        """,
    ),
    (
        "supplier_cycles",
        """
        CREATE INDEX IF NOT EXISTS idx_supplier_cycles_status_closed
        ON supplier_cycles(status, closed_at)
        """,
    ),
    (
        "flow_runs",
        """
        CREATE INDEX IF NOT EXISTS idx_flow_runs_finished
        ON flow_runs(finished_at)
        """,
    ),
    (
        "supplier_queries",
        """
        CREATE INDEX IF NOT EXISTS idx_supplier_queries_unused
        ON supplier_queries(attempts, last_used_at, updated_at)
        """,
    ),
)


def apply(connection: Connection) -> None:
    """Add the cleanup stamp and the retention lookup indexes.

    A legacy database may record the previous versions without the tables
    they describe; a missing table must not stop the migration.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    if connection.has_table("runtime_state") and (
        "last_cleanup_at" not in connection.columns("runtime_state")
    ):
        connection.execute(_RUNTIME_STATE_COLUMN)
    for table, statement in _INDEXES:
        if connection.has_table(table):
            connection.execute(statement)


__all__ = ["VERSION", "apply"]
