"""Failure streak of title assignment per stock file.

The table keeps one row per SHA-256 file name. Every failed title pass
increments ``failures``, a successful pass removes the row, and a row whose
file disappeared is pruned by the title flow. The migration only adds the new
table, so existing data is untouched.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0009"

_TITLE_FAILURES = """
CREATE TABLE IF NOT EXISTS title_failures (
    sha256 TEXT PRIMARY KEY,
    failures INTEGER NOT NULL,
    first_failed_at TEXT NOT NULL,
    last_failed_at TEXT NOT NULL,
    last_error TEXT NOT NULL
)
"""


def apply(connection: Connection) -> None:
    """Create the title failure table when it is absent.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_TITLE_FAILURES)


__all__ = ["VERSION", "apply"]
