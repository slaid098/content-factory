"""Synchronize the SQLite stock index with the content directory."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from content_factory.constants import CONTENT_DIR, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.lock import PUBLISH_LOCK, lock_path, locked
from content_factory.db.manifest import ORIGIN_LEGACY, ensure_asset, existing_paths
from content_factory.db.stock import asset_ids, prune_missing, upsert_items
from content_factory.exceptions.errors import DatabaseError, LockError
from content_factory.schemas.database.port import Connection
from content_factory.schemas.stock.layout import StockFile
from content_factory.services.stock.layout import stock_files

_ScanRow = tuple[StockFile, int, str]


def sync_stock(data_dir: Path) -> int:
    """Index every stock file on disk and prune undelivered missing rows.

    The scan is one pass over ``content``; paths are stored relative to
    ``data_dir`` in POSIX form. A repeated call is idempotent: delivered rows
    keep their delivery history, no duplicate path appears and the logical
    ``asset_id`` of a file stays the same. A file without a manifest is
    legacy stock: it gets an identity and the ``{"legacy": true}`` provenance
    without invented titles or production details.

    Args:
        data_dir: Root of the runtime data directory.

    Returns:
        Number of rows in the stock table after synchronization.
    """
    try:
        with locked(lock_path(data_dir / DB_DIR, PUBLISH_LOCK)):
            connection = connect(data_dir / DB_DIR / DB_FILENAME)
            try:
                rows = _scan(data_dir)
                _ensure_legacy_manifests(connection, rows, data_dir)
                upsert_items(connection, rows)
                prune_missing(
                    connection,
                    {item.path.as_posix() for item, _, _ in rows},
                    data_dir=data_dir,
                )
                connection.commit()
                return _row_count(connection)
            finally:
                connection.close()
    except LockError as ex:
        raise DatabaseError("не удалось заблокировать индекс стока") from ex


def _ensure_legacy_manifests(
    connection: Connection,
    rows: list[_ScanRow],
    data_dir: Path,
) -> None:
    """Create a legacy manifest for every scanned path that has none.

    A path whose stock row already has a logical identity reuses it, so a
    manifest dropped by retention never changes ``asset_id``. The manifest is
    stamped with the moment of the write, not the file mtime, so it receives
    the full retention window instead of expiring immediately.
    """
    paths = [item.path.as_posix() for item, _, _ in rows]
    known = existing_paths(connection, paths)
    identities = asset_ids(connection, paths)
    for item, _, _ in rows:
        path = item.path.as_posix()
        if path in known:
            continue
        ensure_asset(
            connection,
            path,
            asset_id=identities.get(path),
            asset_sha256=_sha256_file(data_dir / item.path),
            profile_id=item.profile_id,
            theme=item.niche,
            language=item.language,
            content_type=item.content_type.value,
            origin=ORIGIN_LEGACY,
            data={"legacy": True},
        )
        known.add(path)


def _sha256_file(path: Path) -> str:
    """Return the SHA-256 of a legacy file, or an empty string when unreadable."""
    try:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as ex:
        logger.bind(path=str(path), error=ex, error_type=type(ex).__name__).warning(
            "Не удалось прочитать файл стока {} для манифеста", path
        )
        return ""
    return digest.hexdigest()


def _scan(data_dir: Path) -> list[_ScanRow]:
    """Read the stock directory and build one upsert row per readable file."""
    rows: list[_ScanRow] = []
    for item in stock_files(data_dir / CONTENT_DIR, content_type=None):
        try:
            stat = item.path.stat()
        except OSError as ex:
            logger.bind(
                path=str(item.path),
                error=ex,
                error_type=type(ex).__name__,
            ).warning("Не удалось прочитать файл стока {} и он пропущен", item.path)
            continue
        rows.append(
            (
                StockFile(
                    niche=item.niche,
                    language=item.language,
                    path=item.path.relative_to(data_dir),
                    profile_id=item.profile_id,
                    content_type=item.content_type,
                ),
                stat.st_size,
                _created_at(stat.st_mtime),
            )
        )
    return rows


def _created_at(mtime: float) -> str:
    """Serialize a file modification time as ISO 8601 UTC."""
    return datetime.fromtimestamp(mtime, tz=UTC).isoformat()


def _row_count(connection: Connection) -> int:
    """Return the number of rows in the stock table."""
    row = connection.execute("SELECT COUNT(*) FROM stock_items").fetchone()
    return 0 if row is None else int(row[0])


__all__ = ["sync_stock"]
