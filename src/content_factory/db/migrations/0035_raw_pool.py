"""Raw supplier pool and per-profile claim bindings.

``raw_items`` describes supplier files stored under ``data_dir/raw``;
``raw_claims`` binds one raw item to one profile variant item. There are no
foreign keys, matching the production item queue: the pool is portable
between SQLite and PostgreSQL and the statements are safe to apply twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0035"

_RAW_ITEMS = """
CREATE TABLE IF NOT EXISTS raw_items (
    raw_id TEXT PRIMARY KEY,
    supplier_id TEXT NOT NULL,
    variant_id TEXT NOT NULL,
    content_type TEXT NOT NULL,
    path TEXT NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
)
"""

_RAW_CLAIMS = """
CREATE TABLE IF NOT EXISTS raw_claims (
    raw_id TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    variant_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    claim_index INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (raw_id, profile_id, variant_id)
)
"""

_RAW_ITEMS_POOL_INDEX = """
CREATE INDEX IF NOT EXISTS idx_raw_items_pool
ON raw_items (supplier_id, variant_id, content_type, created_at, raw_id)
"""

_RAW_CLAIMS_ITEM_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_raw_claims_item
ON raw_claims (profile_id, variant_id, item_key)
"""

_RAW_CLAIMS_INDEX_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_raw_claims_index
ON raw_claims (raw_id, claim_index)
"""


def apply(connection: Connection) -> None:
    """Create the raw pool tables and their indexes.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_RAW_ITEMS)
    connection.execute(_RAW_CLAIMS)
    connection.execute(_RAW_ITEMS_POOL_INDEX)
    connection.execute(_RAW_CLAIMS_ITEM_INDEX)
    connection.execute(_RAW_CLAIMS_INDEX_INDEX)


__all__ = ["VERSION", "apply"]
