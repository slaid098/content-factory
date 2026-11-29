"""Widen the planned seed of a generator item to 64 bits.

The batch plan draws seeds below ``2**48``: a 32-bit ``INTEGER`` column cannot
store them, so the journal rejected the plan before the first render. SQLite
already keeps every integer in 64 bits, therefore only PostgreSQL needs the
column type change.

The migration is forward-only: older rows stay valid, and applying it twice is
safe because the runner records the version once.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0007"

_WIDEN_SEED = """
ALTER TABLE generator_items
ALTER COLUMN seed TYPE BIGINT
"""


def apply(connection: Connection) -> None:
    """Store the full 48-bit seed of a planned item on PostgreSQL.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    if connection.dialect == "postgres":
        connection.execute(_WIDEN_SEED)


__all__ = ["VERSION", "apply"]
