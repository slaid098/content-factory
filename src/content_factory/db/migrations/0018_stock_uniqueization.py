"""Uniqueization metadata of one stock copy.

``stock_uniqueization`` is keyed by the relative stock path of the published
video and carries the deterministic ``copy_id`` of the logical uniq copy. The
table is separate from ``stock_items`` so an old stock index stays readable and
a delivered row keeps its history after the media file is removed.

The migration is portable between SQLite and PostgreSQL and safe to apply on a
database that already has the table.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0018"

_STOCK_UNIQUEIZATION = """
CREATE TABLE IF NOT EXISTS stock_uniqueization (
    path TEXT PRIMARY KEY,
    copy_id TEXT NOT NULL UNIQUE,
    source_sha256 TEXT NOT NULL,
    copy_index INTEGER NOT NULL,
    copy_sha256 TEXT NOT NULL,
    engine_version TEXT NOT NULL,
    recipe_version TEXT NOT NULL,
    seed BIGINT NOT NULL,
    effects TEXT NOT NULL,
    qc TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""


def apply(connection: Connection) -> None:
    """Create the uniqueization metadata table.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_STOCK_UNIQUEIZATION)


__all__ = ["VERSION", "apply"]
