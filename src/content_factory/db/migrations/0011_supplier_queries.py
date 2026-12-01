"""Supplier query journal stored next to the operational database.

The file ``<language>.txt`` is only a seed: every query, its state and its
attempt counter live in this table, so the supplier can cool down and retire
queries that do not produce downloaded videos.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0011"

_QUERIES = """
CREATE TABLE IF NOT EXISTS supplier_queries (
    language TEXT NOT NULL,
    query TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'cooling', 'retired')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_used_at TEXT,
    cooldown_until TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (language, query)
)
"""


def apply(connection: Connection) -> None:
    """Create the supplier query journal table.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_QUERIES)


__all__ = ["VERSION", "apply"]
