"""Provenance of one delivered profile asset, keyed by its logical identity.

The table links the generation key of a planned video to its raw pool item
and to the final profile asset: ``generation key -> raw_id -> asset_id``. The
common fields and the type-specific extras live in one JSON payload, so a new
profile type can add its own keys without another migration. Rows are kept for
180 days and removed by the shared cleanup flow.

Statements are portable between SQLite and PostgreSQL and safe to apply twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0040"

_ASSET_PROVENANCE = """
CREATE TABLE IF NOT EXISTS asset_provenance (
    asset_id TEXT PRIMARY KEY,
    raw_id TEXT,
    generation_key TEXT,
    supplier_id TEXT,
    variant_id TEXT,
    payload TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
)
"""

_CREATED_INDEX = """
CREATE INDEX IF NOT EXISTS idx_asset_provenance_created
ON asset_provenance (created_at)
"""

_RAW_INDEX = """
CREATE INDEX IF NOT EXISTS idx_asset_provenance_raw
ON asset_provenance (raw_id)
"""


def apply(connection: Connection) -> None:
    """Create the asset provenance table and its lookup indexes.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_ASSET_PROVENANCE)
    connection.execute(_CREATED_INDEX)
    connection.execute(_RAW_INDEX)


__all__ = ["VERSION", "apply"]
