"""Supplier session gate keyed by profile.

The table stores one row per supplier profile: the earliest moment of the next
session, the moment of the active claim and the last update. The gate is
claimed and finished with single conditional statements, so two workers never
start a session for the same profile at once.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0010"

_SESSIONS = """
CREATE TABLE IF NOT EXISTS supplier_sessions (
    profile_id TEXT PRIMARY KEY,
    next_session_at TEXT,
    claimed_at TEXT,
    updated_at TEXT NOT NULL
)
"""


def apply(connection: Connection) -> None:
    """Create the supplier session gate table.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_SESSIONS)


__all__ = ["VERSION", "apply"]
