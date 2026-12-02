"""Indexes of the supplier cycle analysis.

Opening a cycle, closing it on terminal video statuses and computing the
funnel read the cycle tables and the video queue by cycle; the query policy
reads finished runs by query. The indexes keep those per-tick reads off a full
table scan once the journal grows. The migration adds no columns, so it is
safe on an empty database and on a populated one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0013"

_INDEXES = (
    (
        "videos",
        """
        CREATE INDEX IF NOT EXISTS idx_videos_cycle_status
        ON videos(cycle_id, status)
        """,
    ),
    (
        "supplier_cycle_queries",
        """
        CREATE INDEX IF NOT EXISTS idx_supplier_cycle_queries_lookup
        ON supplier_cycle_queries(language, query, finished_at)
        """,
    ),
    (
        "supplier_cycles",
        """
        CREATE INDEX IF NOT EXISTS idx_supplier_cycles_status
        ON supplier_cycles(status, opened_at)
        """,
    ),
)


def apply(connection: Connection) -> None:
    """Create the cycle lookup indexes of the tables that exist.

    A legacy database may already record the previous versions without the
    tables they describe; a missing table must not stop the migration.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    for table, statement in _INDEXES:
        if connection.has_table(table):
            connection.execute(statement)


__all__ = ["VERSION", "apply"]
