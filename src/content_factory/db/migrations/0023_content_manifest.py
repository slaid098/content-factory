"""Logical content identity of stock and the production manifest.

``stock_items`` keeps one row per stock path; its new ``content_id`` is a
logical identity that survives a repeated index pass, a profile move and a
delivery. Existing rows receive a UUID4 once, and ``content_manifest`` gets a
matching legacy row keyed by that identity, so a later synchronization never
has to invent a second identity for the same file.

``content_manifest`` is independent of ``stock_items``: it has no foreign key
and outlives a stock row, its archive or the media file. ``path`` is unique and
``asset_sha256`` stays a separate integrity field. The migration is portable
between SQLite and PostgreSQL and safe to apply twice.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection, Row

VERSION = "0023"

_RETENTION_DAYS = 180
_LEGACY_DATA = '{"legacy":true}'

_MANIFEST = """
CREATE TABLE IF NOT EXISTS content_manifest (
    content_id TEXT PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    asset_sha256 TEXT NOT NULL,
    profile_id TEXT,
    profile_type TEXT,
    method TEXT,
    theme TEXT NOT NULL,
    language TEXT NOT NULL,
    content_type TEXT NOT NULL,
    origin TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    data TEXT NOT NULL
)
"""

_ADD_STOCK_CONTENT_ID = "ALTER TABLE stock_items ADD COLUMN content_id TEXT"

_STOCK_UNIQUE_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_stock_items_content_id
ON stock_items(content_id)
"""

_MANIFEST_INDEXES = (
    """
    CREATE INDEX IF NOT EXISTS idx_content_manifest_asset_sha256
    ON content_manifest(asset_sha256)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_content_manifest_profile_id
    ON content_manifest(profile_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_content_manifest_created_at
    ON content_manifest(created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_content_manifest_expires_at
    ON content_manifest(expires_at)
    """,
)

_SELECT_STOCK = """
SELECT path, language, niche, profile_id, created_at, content_id, {content_type} AS content_type
FROM stock_items
"""

_INSERT_MANIFEST = """
INSERT INTO content_manifest (
    content_id, path, asset_sha256, profile_id, profile_type, method, theme,
    language, content_type, origin, created_at, expires_at, data
) VALUES (?, ?, '', ?, NULL, NULL, ?, ?, ?, 'legacy', ?, ?, ?)
ON CONFLICT(path) DO NOTHING
"""


def apply(connection: Connection) -> None:
    """Create the manifest table and give every stock row one identity.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_MANIFEST)
    if connection.has_table("stock_items"):
        columns = connection.columns("stock_items")
        if "content_id" not in columns:
            connection.execute(_ADD_STOCK_CONTENT_ID)
        _backfill_stock(connection, columns)
        connection.execute(_STOCK_UNIQUE_INDEX)
    for statement in _MANIFEST_INDEXES:
        connection.execute(statement)


def _backfill_stock(connection: Connection, columns: set[str]) -> None:
    """Give every stock row an identity and a matching legacy manifest."""
    content_type = "content_type" if "content_type" in columns else "'video'"
    rows = connection.execute(_SELECT_STOCK.format(content_type=content_type)).fetchall()
    for row in rows:
        path = str(row["path"])
        content_id = _content_id(connection, row)
        connection.execute(
            "UPDATE stock_items SET content_id = ? WHERE path = ?",
            (content_id, path),
        )
        created_at = str(row["created_at"])
        connection.execute(
            _INSERT_MANIFEST,
            (
                content_id,
                path,
                None if row["profile_id"] is None else str(row["profile_id"]),
                str(row["niche"]),
                str(row["language"]),
                str(row["content_type"] or "video"),
                created_at,
                _expires_at(created_at),
                _LEGACY_DATA,
            ),
        )


def _content_id(connection: Connection, row: Row) -> str:
    """Return the stored manifest identity or the existing stock identity."""
    path = str(row["path"])
    manifest = connection.execute(
        "SELECT content_id FROM content_manifest WHERE path = ?",
        (path,),
    ).fetchone()
    if manifest is not None:
        return str(manifest["content_id"])
    current = row["content_id"]
    return str(current) if current else str(uuid4())


def _expires_at(created_at: str) -> str:
    """Return ``created_at`` plus the manifest retention window."""
    try:
        moment = datetime.fromisoformat(created_at)
    except ValueError:
        moment = datetime.now(UTC)
    return (moment + timedelta(days=_RETENTION_DAYS)).isoformat()


__all__ = ["VERSION", "apply"]
