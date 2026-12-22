"""Logical content identity and the production manifest of stock assets.

``content_manifest`` keeps the provenance that survives deletion of the stock
row, its archive and the media file itself. Its primary key is the logical
``asset_id``, not a hash of the bytes: two files with identical content get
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
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from loguru import logger

from content_factory.db.connection import connect_readonly, db_exists
from content_factory.db.errors import DatabaseError
from content_factory.schemas.content.delivery import DeliveryAsset

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection, Row

MANIFEST_TTL_DAYS = 180

ORIGIN_GENERATION = "generation"
ORIGIN_UNIQUEIZATION = "uniqueization"
ORIGIN_GENERAL = "general"
ORIGIN_LEGACY = "legacy"

_BATCH_SIZE = 500

_MANIFEST_COLUMNS = """
    asset_id, path, asset_sha256, profile_id, profile_type, method, theme,
    language, content_type, origin, created_at, expires_at, data
"""

_INSERT = f"""
INSERT INTO content_manifest ({_MANIFEST_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(path) DO NOTHING
"""

_SELECT = f"""
SELECT {_MANIFEST_COLUMNS}
FROM content_manifest
WHERE path = ?
"""

_SELECT_BY_ASSET_ID = f"""
SELECT {_MANIFEST_COLUMNS}
FROM content_manifest
WHERE asset_id = ?
"""

_INSERT_DELIVERY = """
INSERT INTO delivery_manifest (
    request_id, asset_id, entry, path, asset_sha256, language, content_type,
    profile_id, title, hashtags, text, uniqueization, delivered_at, expires_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT DO NOTHING
"""

_EXTEND_DELIVERY = """
UPDATE content_manifest
SET expires_at = ?
WHERE path = ?
"""

_DELIVERY_SIGNATURE = """
SELECT asset_id, entry, path, asset_sha256, language, content_type,
       profile_id, title, hashtags, text, uniqueization
FROM delivery_manifest
WHERE request_id = ?
ORDER BY entry
"""

_DELETE_DELIVERY = "DELETE FROM delivery_manifest WHERE request_id = ?"

_PURGE = "DELETE FROM content_manifest WHERE expires_at < ?"

_PURGE_DELIVERY = "DELETE FROM delivery_manifest WHERE expires_at < ?"


@dataclass(frozen=True, slots=True)
class ContentManifest:
    """One stored production manifest of a stock asset."""

    asset_id: str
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


def ensure_asset(
    connection: Connection,
    path: str,
    *,
    asset_id: str | None = None,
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
    the same path returns the first ``asset_id``, ``created_at`` and data, so
    publication, download and synchronization are idempotent. Different paths
    always receive different identities, even when their bytes are identical.

    Args:
        connection: Open connection to the operational database.
        path: Relative POSIX stock path of the asset.
        asset_id: Existing logical identity to reuse when the path has no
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
            asset_id or str(uuid4()),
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


def load_manifests(db_path: Path, paths: Sequence[str]) -> dict[str, ContentManifest]:
    """Read the production manifests of stock paths by their relative names.

    A missing or unreadable database must not stop delivery: the caller treats
    every record as one it cannot pack. A manifest without a logical identity
    is omitted, so the caller skips that asset instead of inventing an id.

    Args:
        db_path: Path to the operational SQLite database.
        paths: Relative POSIX stock paths selected for delivery.

    Returns:
        Mapping from stock path to its stored manifest.
    """
    if not paths or not db_exists(db_path):
        return {}
    manifests: dict[str, ContentManifest] = {}
    try:
        connection = connect_readonly(db_path)
        try:
            for start in range(0, len(paths), _BATCH_SIZE):
                batch = list(paths[start : start + _BATCH_SIZE])
                manifests.update(_load_manifests_batch(connection, batch))
        finally:
            connection.close()
    except (OSError, DatabaseError) as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось прочитать манифесты контента"
        )
        return {}
    return manifests


def _load_manifests_batch(
    connection: Connection,
    paths: Sequence[str],
) -> dict[str, ContentManifest]:
    """Read one batch of manifest rows, one placeholder per path."""
    placeholders = ", ".join("?" for _ in paths)
    rows = connection.execute(
        f"SELECT {_MANIFEST_COLUMNS} FROM content_manifest WHERE path IN ({placeholders})",
        list(paths),
    ).fetchall()
    return {str(row["path"]): _row(row) for row in rows if str(row["asset_id"] or "").strip()}


def load_manifest_by_asset_id(
    db_path: Path,
    asset_id: str,
    *,
    now: datetime | None = None,
) -> ContentManifest | None:
    """Read one production manifest by its logical asset id.

    A missing or unreadable database, an unknown identity, malformed stored
    provenance and a manifest whose retention deadline has passed all look
    like an absent asset to the caller.

    Args:
        db_path: Path to the operational SQLite database.
        asset_id: Logical identity of the asset.
        now: Moment used to reject an expired manifest; defaults to UTC now.

    Returns:
        Stored manifest, or ``None`` when it is absent or expired.
    """
    key = str(asset_id).strip()
    if not key or not db_exists(db_path):
        return None
    try:
        connection = connect_readonly(db_path)
        try:
            row = connection.execute(_SELECT_BY_ASSET_ID, (key,)).fetchone()
        finally:
            connection.close()
        if row is None:
            return None
        manifest = _row(row)
    except (OSError, DatabaseError, ValueError) as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось прочитать манифест контента по asset_id"
        )
        return None
    if _manifest_expired(manifest.expires_at, now):
        return None
    return manifest


def _manifest_expired(deadline: str, now: datetime | None) -> bool:
    """Return whether *deadline* is already past the comparison moment."""
    try:
        moment = datetime.fromisoformat(deadline)
    except ValueError:
        return True
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return moment <= current


def save_delivery(
    connection: Connection,
    request_id: str,
    delivered_at: str,
    assets: Sequence[DeliveryAsset],
) -> int:
    """Snapshot the delivered values and extend their production manifests.

    A repeated identical snapshot is left in place, so the same request never
    creates duplicates. When the delivered values of a request change, its
    snapshot rows are replaced in the same transaction: an expired archive
    rebuilt under the same ``request_id`` then keeps the values actually
    handed out instead of the stale first delivery. The manifest deadline of
    every asset is set to the delivery snapshot deadline, so both survive the
    same retention window.

    Args:
        connection: Open connection to the operational database.
        request_id: Client request identifier that received the archive.
        delivered_at: ISO 8601 delivery moment.
        assets: Delivered assets in archive entry order.

    Returns:
        Number of rows written to the snapshot; zero when the same request
        already holds the identical snapshot.
    """
    deadline = expires_at(delivered_at)
    rows = [
        (
            request_id,
            asset.asset_id,
            entry,
            asset.relative,
            asset.asset_sha256,
            asset.language,
            asset.content_type.value,
            asset.profile_id,
            asset.title,
            json.dumps(list(asset.hashtags), ensure_ascii=False),
            asset.text,
            None if asset.uniqueization is None else _dump_json(asset.uniqueization),
            delivered_at,
            deadline,
        )
        for entry, asset in enumerate(assets, start=1)
    ]
    if not rows:
        return 0
    existing = [
        (
            row["asset_id"],
            row["entry"],
            row["path"],
            row["asset_sha256"],
            row["language"],
            row["content_type"],
            row["profile_id"],
            row["title"],
            row["hashtags"],
            row["text"],
            row["uniqueization"],
        )
        for row in connection.execute(_DELIVERY_SIGNATURE, (request_id,)).fetchall()
    ]
    if existing and existing == [row[1:12] for row in rows]:
        connection.executemany(
            _EXTEND_DELIVERY,
            [(deadline, asset.relative) for asset in assets],
        )
        return 0
    if existing:
        connection.execute(_DELETE_DELIVERY, (request_id,))
    inserted = connection.executemany(_INSERT_DELIVERY, rows).rowcount
    connection.executemany(
        _EXTEND_DELIVERY,
        [(deadline, asset.relative) for asset in assets],
    )
    return max(inserted, 0)


def expires_at(created_at: str) -> str:
    """Return the retention deadline of a manifest created at *created_at*."""
    try:
        moment = datetime.fromisoformat(created_at)
    except ValueError:
        moment = datetime.now(UTC)
    return (moment + timedelta(days=MANIFEST_TTL_DAYS)).isoformat()


def purge_expired(connection: Connection, *, now: datetime | None = None) -> int:
    """Delete manifests whose retention deadline has passed.

    Both the production manifest and the delivery snapshot are purged. The
    caller commits. Deleting a manifest never touches stock, archives or the
    media file; it only drops provenance older than the retention window.

    Args:
        connection: Open connection to the operational database.
        now: Moment used for the comparison; defaults to UTC now.

    Returns:
        Number of removed manifest rows of both tables.
    """
    moment = (now or datetime.now(UTC)).isoformat()
    removed = connection.execute(_PURGE, (moment,)).rowcount
    removed += connection.execute(_PURGE_DELIVERY, (moment,)).rowcount
    return removed


def connect_manifest(data_dir: Path) -> Connection:
    """Open the operational database connection for a publication adapter."""
    from content_factory.constants import DB_DIR, DB_FILENAME
    from content_factory.db.connection import connect

    return connect(data_dir / DB_DIR / DB_FILENAME)


def file_sha256(path: Path) -> str:
    """Compute the SHA-256 of a file in fixed-size chunks."""
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def add_publish_metadata(
    data: dict[str, object],
    *,
    content_type: str,
    sidecar_sha256: str,
    width: int | None = None,
    height: int | None = None,
) -> dict[str, object]:
    """Attach publish metadata shared by recipe and legacy manifests.

    Args:
        data: Manifest data payload to enrich in place.
        content_type: ``photo`` or ``video``.
        sidecar_sha256: SHA-256 of the published sidecar file.
        width: Profile photo width, when known.
        height: Profile photo height, when known.

    Returns:
        The same mapping with photo sidecar metadata added.
    """
    if content_type == "photo":
        data["sidecar_sha256"] = sidecar_sha256
        if width is not None and width > 0:
            data["width"] = width
        if height is not None and height > 0:
            data["height"] = height
    return data


def _row(row: Row) -> ContentManifest:
    """Build one manifest from a selected row."""
    return ContentManifest(
        asset_id=str(row["asset_id"]),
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
    "add_publish_metadata",
    "connect_manifest",
    "ensure_asset",
    "file_sha256",
    "existing_paths",
    "expires_at",
    "load_manifest_by_asset_id",
    "load_manifests",
    "purge_expired",
    "save_delivery",
]
