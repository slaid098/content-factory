"""Lease deadline of a generator server retained between steps and ticks.

A rented Vast.ai server may outlive the worker pass that opened it. The
``lease_until`` column records how long the journal row may idle before the
idle sweep destroys it; a live production item lease always outranks it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0038"

_LEASE = "ALTER TABLE generator_servers ADD COLUMN lease_until TEXT"


def apply(connection: Connection) -> None:
    """Add the retention deadline to the server journal.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    if not connection.has_table("generator_servers"):
        return
    if "lease_until" in connection.columns("generator_servers"):
        return
    connection.execute(_LEASE)


__all__ = ["VERSION", "apply"]
