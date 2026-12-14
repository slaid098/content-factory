"""Logical content identity and the production manifest of stock assets.

``content_manifest`` keeps the provenance that survives deletion of the stock
row, its archive and the media file itself. Its primary key is the logical
``content_id``, not a hash of the bytes: two files with identical content get
different identities, while a repeated write of the same path keeps the first
one. ``asset_sha256`` stays a separate integrity field and still links a
General download to ``titles.sha256``.

The module is driver-agnostic: statements use the shared ``?`` placeholders,
and UUID4 is generated in Python so SQLite and PostgreSQL produce the same
identity on every call.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection, Row

MANIFEST_TTL_DAYS = 180

ORIGIN_GENERATION = "generation"
ORIGIN_UNIQUEIZATION = "uniqueization"
ORIGIN_GENERAL = "general"
ORIGIN_LEGACY = "legacy"

_BATCH_SIZE = 500

_INSERT = """
INSERT INTO content_manifest (
    content_id, path, asset_sha256, profile_id, profile_type, method, theme,
    language, content_type, origin, created_at, expires_at, data
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(path) DO NOTHING
"""

_SELECT = """
SELECT
    content_id, path, asset_sha256, profile_id, profile_type, method, theme,
    language, content_type, origin, created_at, expires_at, data
FROM content_manifest
WHERE path = ?
"""

_PURGE = "DELETE FROM content_manifest WHERE expires_at < ?"


@dataclass(frozen=True, slots=True)
class ContentManifest:
    """One stored production manifest of a stock asset."""

    content_id: str
    path: str
    asset_sha256: str
    profile_id: str | None
    profile_type: str | None
    method: str | None
    theme: str
    language: str
    content_type: str
    origin: str
    created_at: str
    expires_at: str
    data: Mapping[str, object]


def ensure_content(
    connection: Connection,
    path: str,
    *,
    content_id: str | None = None,
    asset_sha256: str = "",
    profile_id: str | None = None,
    profile_type: str | None = None,
    method: str | None = None,
    theme: str,
    language: str,
    content_type: str,
    origin: str,
    data: Mapping[str, object] | None = None,
    created_at: str | None = None,
) -> ContentManifest:
    """Create the manifest of one path once and return the stored row.

    The identity is generated only when the path is new. A repeated call for
    the same path returns the first ``content_id``, ``created_at`` and data, so
    publication, download and synchronization are idempotent. Different paths
    always receive different identities, even when their bytes are identical.

    Args:
        connection: Open connection to the operational database.
        path: Relative POSIX stock path of the asset.
        content_id: Existing logical identity to reuse when the path has no
            manifest yet; defaults to a fresh UUID4.
        asset_sha256: SHA-256 of the media bytes, empty when unknown.
        profile_id: Profile identifier, ``None`` for General and legacy rows.
        profile_type: ``shorts`` or ``posts`` when the profile is known.
        method: Production method when the profile is known.
        theme: Profile niche; ``general`` for General content.
        language: Language code of the asset.
        content_type: ``video`` or ``photo``.
        origin: Production route: generation, uniqueization, general or
            legacy.
        data: JSON-serializable production provenance.
        created_at: ISO 8601 creation moment; defaults to the current UTC time.

    Returns:
        The stored manifest, including the existing identity of a known path.
    """
    moment = created_at or datetime.now(UTC).isoformat()
    connection.execute(
        _INSERT,
        (
            content_id or str(uuid4()),
            path,
            asset_sha256,
            profile_id,
            profile_type,
            method,
            theme,
            language,
            content_type,
            origin,
            moment,
            expires_at(moment),
            _dump_json({} if data is None else data),
        ),
    )
    row = connection.execute(_SELECT, (path,)).fetchone()
    if row is None:  # pragma: no cover - guarded by the insert above
        raise ValueError(f"manifest не найден после записи: {path}")
    return _row(row)


def existing_paths(connection: Connection, paths: Sequence[str]) -> set[str]:
    """Return which of *paths* already have a manifest row."""
    found: set[str] = set()
    for start in range(0, len(paths), _BATCH_SIZE):
        batch = list(paths[start : start + _BATCH_SIZE])
        placeholders = ", ".join("?" for _ in batch)
        rows = connection.execute(
            f"SELECT path FROM content_manifest WHERE path IN ({placeholders})",
            batch,
        ).fetchall()
        found.update(str(row["path"]) for row in rows)
    return found


def expires_at(created_at: str) -> str:
    """Return the retention deadline of a manifest created at *created_at*."""
    try:
        moment = datetime.fromisoformat(created_at)
    except ValueError:
        moment = datetime.now(UTC)
    return (moment + timedelta(days=MANIFEST_TTL_DAYS)).isoformat()


def purge_expired(connection: Connection, *, now: datetime | None = None) -> int:
    """Delete manifests whose retention deadline has passed.

    The caller commits. Deleting a manifest never touches stock, archives or
    the media file; it only drops provenance older than the retention window.

    Args:
        connection: Open connection to the operational database.
        now: Moment used for the comparison; defaults to UTC now.

    Returns:
        Number of removed manifest rows.
    """
    moment = (now or datetime.now(UTC)).isoformat()
    return connection.execute(_PURGE, (moment,)).rowcount


def _row(row: Row) -> ContentManifest:
    """Build one manifest from a selected row."""
    return ContentManifest(
        content_id=str(row["content_id"]),
        path=str(row["path"]),
        asset_sha256=str(row["asset_sha256"]),
        profile_id=None if row["profile_id"] is None else str(row["profile_id"]),
        profile_type=None if row["profile_type"] is None else str(row["profile_type"]),
        method=None if row["method"] is None else str(row["method"]),
        theme=str(row["theme"]),
        language=str(row["language"]),
        content_type=str(row["content_type"]),
        origin=str(row["origin"]),
        created_at=str(row["created_at"]),
        expires_at=str(row["expires_at"]),
        data=_load_json(str(row["data"])),
    )


def _dump_json(value: Mapping[str, object]) -> str:
    """Serialize provenance deterministically."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _load_json(value: str) -> dict[str, object]:
    """Parse stored provenance, rejecting a non-object document."""
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise ValueError("manifest data должен быть JSON-объектом")
    return {str(key): item for key, item in parsed.items()}


__all__ = [
    "MANIFEST_TTL_DAYS",
    "ORIGIN_GENERAL",
    "ORIGIN_GENERATION",
    "ORIGIN_LEGACY",
    "ORIGIN_UNIQUEIZATION",
    "ContentManifest",
    "ensure_content",
    "existing_paths",
    "expires_at",
    "purge_expired",
]
