"""Explicit multi-channel flag of a profile in the database registry.

The flag lives only in the ``profiles`` table and is set once at creation; an
existing profile keeps ``false`` after the upgrade. The migration is portable
between SQLite and PostgreSQL and safe to apply twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0033"

_ADD_MULTI_CHANNEL = "ALTER TABLE profiles ADD COLUMN multi_channel INTEGER NOT NULL DEFAULT 0"


def apply(connection: Connection) -> None:
    """Add the ``multi_channel`` column of ``profiles`` when absent.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    if not connection.has_table("profiles"):
        return
    if "multi_channel" not in connection.columns("profiles"):
        connection.execute(_ADD_MULTI_CHANNEL)


__all__ = ["VERSION", "apply"]
