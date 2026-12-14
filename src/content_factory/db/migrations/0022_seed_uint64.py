"""Store the full uint64 uniq seed without narrowing it.

The uniq engine derives its seed over the whole ``uint64`` range, while
``generator_items.seed`` and ``stock_uniqueization.seed`` were created as
signed ``BIGINT``: a seed above ``2**63 - 1`` failed before the row was
written. ``NUMERIC(20,0)`` holds every value of ``0..18446744073709551615``
and is read back as an exact integer.

SQLite keeps every integer in 64 bits, so only PostgreSQL needs the column
type change. The migration is forward-only and converts the existing values
in place, without a backfill.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0022"

_WIDEN_ITEM_SEED = """
ALTER TABLE generator_items
ALTER COLUMN seed TYPE NUMERIC(20,0)
"""

_WIDEN_UNIQUEIZATION_SEED = """
ALTER TABLE stock_uniqueization
ALTER COLUMN seed TYPE NUMERIC(20,0)
"""


def apply(connection: Connection) -> None:
    """Widen both uniq seed columns on PostgreSQL.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    if connection.dialect == "postgres":
        connection.execute(_WIDEN_ITEM_SEED)
        connection.execute(_WIDEN_UNIQUEIZATION_SEED)


__all__ = ["VERSION", "apply"]
