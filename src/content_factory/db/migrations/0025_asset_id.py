"""Rename the logical production identity of stock assets to ``asset_id``.

The random logical UUID of a production result used to be called
``content_id``. That name is reserved for the future Content ID, which will
identify media by its content, so every runtime contract renames the column to
``asset_id``. ``asset_sha256`` stays the separate integrity field.

The migration runs on SQLite and PostgreSQL and is safe to apply twice. SQLite
renames the columns in place and rebuilds the unique stock index under its new
name; PostgreSQL renames the columns and the index. Primary keys, unique
constraints and the retention index are preserved because only names change.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0025"

_OLD = "content_id"
_NEW = "asset_id"
_TABLES = ("stock_items", "content_manifest", "delivery_manifest")
_OLD_INDEX = "idx_stock_items_content_id"
_NEW_INDEX = "idx_stock_items_asset_id"


def apply(connection: Connection) -> None:
    """Rename ``content_id`` to ``asset_id`` in the operational tables.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    for table in _TABLES:
        _rename_column(connection, table)
    _rename_stock_index(connection)


def _rename_column(connection: Connection, table: str) -> None:
    """Rename the identity column of one table when the old name is present."""
    if not connection.has_table(table):
        return
    columns = connection.columns(table)
    if _OLD not in columns:
        return
    if _NEW in columns:
        raise ValueError(f"в таблице {table} есть и {_OLD}, и {_NEW}: имя неоднозначно")
    connection.execute(f"ALTER TABLE {table} RENAME COLUMN {_OLD} TO {_NEW}")


def _rename_stock_index(connection: Connection) -> None:
    """Keep the unique stock identity index under its new name."""
    if not connection.has_table("stock_items"):
        return
    if _NEW not in connection.columns("stock_items"):
        return
    if connection.dialect == "postgres":
        connection.execute(f"ALTER INDEX IF EXISTS {_OLD_INDEX} RENAME TO {_NEW_INDEX}")
    else:
        connection.execute(f"DROP INDEX IF EXISTS {_OLD_INDEX}")
    connection.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {_NEW_INDEX} ON stock_items({_NEW})")


__all__ = ["VERSION", "apply"]
