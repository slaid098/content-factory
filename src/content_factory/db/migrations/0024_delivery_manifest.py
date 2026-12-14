"""Delivery snapshot of the assets actually handed out.

``delivery_manifest`` keeps the title, hashtags, text, asset hash and
provenance of every delivered asset for the full retention window, so
analytics outlive the 24-hour archive and the stock rows it removed. It has no
foreign key: a stock row, its archive and its media file may all disappear
without touching the snapshot. The primary key includes ``request_id``, so a
repeated request is idempotent and never stores the same asset twice.

"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0024"

_TABLE = """
CREATE TABLE IF NOT EXISTS delivery_manifest (
    request_id TEXT NOT NULL,
    content_id TEXT NOT NULL,
    entry INTEGER NOT NULL,
    path TEXT NOT NULL,
    asset_sha256 TEXT NOT NULL,
    language TEXT NOT NULL,
    content_type TEXT NOT NULL,
    profile_id TEXT,
    title TEXT,
    hashtags TEXT NOT NULL,
    text TEXT,
    uniqueization TEXT,
    delivered_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (request_id, content_id),
    UNIQUE (request_id, entry)
)
"""

_INDEX = """
CREATE INDEX IF NOT EXISTS idx_delivery_manifest_expires_at
ON delivery_manifest(expires_at)
"""


def apply(connection: Connection) -> None:
    """Create the delivery snapshot table and its retention index.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_TABLE)
    connection.execute(_INDEX)


__all__ = ["VERSION", "apply"]
