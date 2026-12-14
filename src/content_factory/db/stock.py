"""Database index of stock files and their delivery history."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from content_factory.db.connection import Connection, connect_readonly, db_exists
from content_factory.db.errors import DatabaseError
from content_factory.db.titles import load_titles
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.stock.layout import StockFile
from content_factory.schemas.stock.uniqueization import StockUniqueization

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Row

_UPSERT = """
INSERT INTO stock_items (
    path, language, niche, content_type, profile_id, size, created_at, delivered_at, request_id
) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)
ON CONFLICT(path) DO UPDATE SET
    language = excluded.language,
    niche = excluded.niche,
    content_type = excluded.content_type,
    size = excluded.size,
    profile_id = COALESCE(excluded.profile_id, stock_items.profile_id)
"""

_BATCH_SIZE = 500

_UNIQUEIZATION_UPSERT = """
INSERT INTO stock_uniqueization (
    path, copy_id, source_sha256, copy_index, copy_sha256, engine_version,
    recipe_version, seed, effects, qc, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(path) DO UPDATE SET
    copy_id = excluded.copy_id,
    source_sha256 = excluded.source_sha256,
    copy_index = excluded.copy_index,
    copy_sha256 = excluded.copy_sha256,
    engine_version = excluded.engine_version,
    recipe_version = excluded.recipe_version,
    seed = excluded.seed,
    effects = excluded.effects,
    qc = excluded.qc
"""

_UNIQUEIZATION_COLUMNS = (
    "path, copy_id, source_sha256, copy_index, copy_sha256, engine_version, "
    "recipe_version, seed, effects, qc, created_at"
)


def upsert_item(
    connection: Connection,
    item: StockFile,
    size: int,
    created_at: str,
) -> None:
    """Insert one stock file or refresh its mutable disk-backed fields.

    The delivery history is never overwritten: ``delivered_at`` and
    ``request_id`` keep their values, and an unknown profile id of a new scan
    does not erase a known one. An existing logical ``content_id`` also keeps
    its value; a fresh row takes the identity of its manifest when one exists.

    Args:
        connection: Open connection to the operational database.
        item: Stock file whose ``path`` is the stored relative POSIX path.
        size: File size in bytes.
        created_at: ISO 8601 creation moment of the stored row.
    """
    params = _params(item, size, created_at)
    connection.execute(_UPSERT, params)
    _link_content_ids(connection, (params[0],))


def upsert_items(
    connection: Connection,
    items: Iterable[tuple[StockFile, int, str]],
) -> None:
    """Insert or refresh many stock files in one batch.

    Args:
        connection: Open connection to the operational database.
        items: ``(file, size, created_at)`` rows of one synchronization pass.
    """
    params = [_params(*row) for row in items]
    connection.executemany(_UPSERT, params)
    _link_content_ids(connection, (row[0] for row in params))


def content_ids(connection: Connection, paths: Iterable[str]) -> dict[str, str]:
    """Return the logical identities already stored for *paths*.

    Paths without an identity are absent from the result. The read is batched
    so a large synchronization pass stays within the SQLite parameter limit.
    """
    unique = list(dict.fromkeys(paths))
    found: dict[str, str] = {}
    for start in range(0, len(unique), _BATCH_SIZE):
        batch = unique[start : start + _BATCH_SIZE]
        placeholders = ", ".join("?" for _ in batch)
        rows = connection.execute(
            f"""
            SELECT path, content_id FROM stock_items
            WHERE content_id IS NOT NULL AND path IN ({placeholders})
            """,
            batch,
        ).fetchall()
        found.update({str(row["path"]): str(row["content_id"]) for row in rows})
    return found


def _link_content_ids(connection: Connection, paths: Iterable[str]) -> None:
    """Fill a missing stock identity from the manifest of its path.

    The update only touches rows whose ``content_id`` is still empty, so a
    repeated index pass and a publication never replace a known identity.
    """
    unique = list(dict.fromkeys(paths))
    for start in range(0, len(unique), _BATCH_SIZE):
        batch = unique[start : start + _BATCH_SIZE]
        placeholders = ", ".join("?" for _ in batch)
        connection.execute(
            f"""
            UPDATE stock_items
            SET content_id = (
                SELECT content_manifest.content_id
                FROM content_manifest
                WHERE content_manifest.path = stock_items.path
            )
            WHERE content_id IS NULL AND path IN ({placeholders})
            """,
            batch,
        )


def prune_missing(
    connection: Connection,
    existing: set[str],
    *,
    data_dir: Path | None = None,
) -> int:
    """Delete undelivered rows whose files are absent from the last scan.

    Delivered rows are history and stay even when their file is gone. Metadata
    rows of paths without a stock row are removed only when their media is also
    absent: with *data_dir* the live file is checked again, so a scan that
    started before a concurrent publication does not drop just-written metadata.

    Args:
        connection: Open connection to the operational database.
        existing: Relative POSIX paths found on disk.
        data_dir: Optional root of the runtime data, used for the live check.

    Returns:
        Number of deleted rows.
    """
    rows = connection.execute("SELECT path FROM stock_items WHERE delivered_at IS NULL").fetchall()
    missing = [str(row[0]) for row in rows if str(row[0]) not in existing]
    removed = 0
    for start in range(0, len(missing), _BATCH_SIZE):
        batch = missing[start : start + _BATCH_SIZE]
        placeholders = ", ".join("?" for _ in batch)
        cursor = connection.execute(
            f"DELETE FROM stock_items WHERE delivered_at IS NULL AND path IN ({placeholders})",
            batch,
        )
        removed += cursor.rowcount
    _prune_uniqueization(connection, existing, data_dir)
    return removed


def _prune_uniqueization(
    connection: Connection,
    existing: set[str],
    data_dir: Path | None,
) -> None:
    """Delete metadata rows whose stock path and media are both gone."""
    rows = connection.execute(
        """
        SELECT u.path FROM stock_uniqueization u
        LEFT JOIN stock_items s ON s.path = u.path
        WHERE s.path IS NULL
        """
    ).fetchall()
    missing = [
        str(row[0])
        for row in rows
        if str(row[0]) not in existing and not _media_survives(data_dir, str(row[0]))
    ]
    for start in range(0, len(missing), _BATCH_SIZE):
        batch = missing[start : start + _BATCH_SIZE]
        placeholders = ", ".join("?" for _ in batch)
        connection.execute(
            f"DELETE FROM stock_uniqueization WHERE path IN ({placeholders})",
            batch,
        )


def _media_survives(data_dir: Path | None, path: str) -> bool:
    """Return whether a metadata path still points at a readable stock file."""
    if data_dir is None:
        return False
    try:
        return (data_dir / path).is_file()
    except OSError:
        return True


def upsert_uniqueization(connection: Connection, item: StockUniqueization) -> None:
    """Insert one uniqueization row or refresh the metadata of its stock path.

    A logical copy has one row: when the same ``copy_id`` is published under a
    new stock path, the previous path is dropped and the row follows the copy.
    The identity fields of the path are replaced, while ``created_at`` keeps the
    moment of the first publication, so an idempotent republish changes nothing.

    Args:
        connection: Open connection to the operational database.
        item: Metadata whose ``path`` is the relative POSIX stock path.
    """
    connection.execute(
        "DELETE FROM stock_uniqueization WHERE copy_id = ? AND path <> ?",
        (item.copy_id, item.path),
    )
    connection.execute(
        _UNIQUEIZATION_UPSERT,
        (
            item.path,
            item.copy_id,
            item.source_sha256,
            item.copy_index,
            item.copy_sha256,
            item.engine_version,
            item.recipe_version,
            item.seed,
            _dump_json(item.effects),
            _dump_json(item.qc),
            item.created_at,
        ),
    )


def delete_uniqueization(connection: Connection, path: str) -> None:
    """Delete the metadata row of one stock path, tolerating its absence."""
    connection.execute("DELETE FROM stock_uniqueization WHERE path = ?", (path,))


def get_uniqueization(connection: Connection, path: str) -> StockUniqueization | None:
    """Return the metadata row of one stock path, or ``None``."""
    row = connection.execute(
        f"SELECT {_UNIQUEIZATION_COLUMNS} FROM stock_uniqueization WHERE path = ?",
        (path,),
    ).fetchone()
    return None if row is None else _uniqueization_from_row(row)


def load_uniqueization(db_path: Path, paths: Sequence[str]) -> dict[str, StockUniqueization]:
    """Read uniqueization metadata of stock paths by their relative POSIX names.

    A missing database, a database without the table or an unreadable database
    must not stop delivery: the caller treats every file as legacy stock. A row
    with a corrupted ``effects`` or ``qc`` document is skipped with a warning,
    because a malformed sidecar is worse than no block at all.

    Args:
        db_path: Path to the operational SQLite database.
        paths: Relative POSIX stock paths selected for delivery.

    Returns:
        Mapping from stock path to its stored metadata.
    """
    if not paths or not db_exists(db_path):
        return {}
    uniqueization: dict[str, StockUniqueization] = {}
    try:
        connection = connect_readonly(db_path)
        try:
            for start in range(0, len(paths), _BATCH_SIZE):
                batch = list(paths[start : start + _BATCH_SIZE])
                uniqueization.update(_load_uniqueization_batch(connection, batch))
        finally:
            connection.close()
    except (OSError, DatabaseError) as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось прочитать metadata уникализации стока"
        )
        return {}
    return uniqueization


def _load_uniqueization_batch(
    connection: Connection,
    paths: Sequence[str],
) -> dict[str, StockUniqueization]:
    """Read one batch of metadata rows, one placeholder per path."""
    placeholders = ", ".join("?" for _ in paths)
    rows = connection.execute(
        f"""
        SELECT {_UNIQUEIZATION_COLUMNS} FROM stock_uniqueization
        WHERE path IN ({placeholders})
        """,
        list(paths),
    ).fetchall()
    result: dict[str, StockUniqueization] = {}
    for row in rows:
        item = _uniqueization_from_row(row)
        if item is None:
            logger.bind(path=str(row["path"])).warning(
                "Metadata уникализации стока повреждена и пропущена: {}",
                row["path"],
            )
            continue
        result[item.path] = item
    return result


def _uniqueization_from_row(row: Row) -> StockUniqueization | None:
    """Build one metadata row, or ``None`` when its JSON documents are broken."""
    try:
        effects = json.loads(str(row["effects"]))
        qc = json.loads(str(row["qc"]))
    except (KeyError, TypeError, ValueError):
        return None
    return StockUniqueization(
        path=str(row["path"]),
        copy_id=str(row["copy_id"]),
        source_sha256=str(row["source_sha256"]),
        copy_index=int(row["copy_index"]),
        copy_sha256=str(row["copy_sha256"]),
        engine_version=str(row["engine_version"]),
        recipe_version=str(row["recipe_version"]),
        seed=int(row["seed"]),
        effects=effects,
        qc=qc,
        created_at=str(row["created_at"]),
    )


def _dump_json(value: object) -> str:
    """Serialize an opaque engine document deterministically."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def list_available(
    connection: Connection,
    language: str,
    *,
    content_type: ContentType = ContentType.VIDEO,
    profile_id: str | None = None,
    niche: str | None = None,
    unassigned_only: bool = False,
) -> list[tuple[str, str | None]]:
    """Return undelivered stock paths of one language and type in path order.

    The filters combine with AND; the type defaults to video, and the other
    filters are off by default, so a call with only ``language`` returns every
    available video row of that language.

    Args:
        connection: Open connection to the operational database.
        language: Validated two- or three-letter language code.
        content_type: Restrict the rows to this media type.
        profile_id: Restrict the rows to this profile id.
        niche: Restrict the rows to this niche such as ``general``.
        unassigned_only: Return only rows without a profile id.

    Returns:
        ``(relative path, profile id)`` pairs; the profile id is ``None`` when
        the file name does not identify one.
    """
    conditions = ["language = ?", "content_type = ?", "delivered_at IS NULL"]
    params: list[str] = [language, content_type.value]
    if profile_id is not None:
        conditions.append("profile_id = ?")
        params.append(profile_id)
    if niche is not None:
        conditions.append("niche = ?")
        params.append(niche)
    if unassigned_only:
        conditions.append("profile_id IS NULL")
    rows = connection.execute(
        f"""
        SELECT path, profile_id FROM stock_items
        WHERE {" AND ".join(conditions)}
        ORDER BY path
        """,
        params,
    ).fetchall()
    return [(str(row[0]), None if row[1] is None else str(row[1])) for row in rows]


def mark_delivered(
    connection: Connection,
    paths: Sequence[str],
    request_id: str,
    now: str,
) -> None:
    """Record the delivery moment and request of the selected stock rows.

    Args:
        connection: Open connection to the operational database.
        paths: Relative POSIX paths of the delivered files.
        request_id: Client request identifier that received the archive.
        now: ISO 8601 delivery moment.
    """
    connection.executemany(
        """
        UPDATE stock_items
        SET delivered_at = ?, request_id = ?
        WHERE path = ?
        """,
        [(now, request_id, path) for path in paths],
    )


def count_ready(
    connection: Connection,
    db_path: Path,
    profile_id: str,
    *,
    needs_title: bool,
    content_type: ContentType = ContentType.VIDEO,
) -> int:
    """Count the undelivered stock files of one profile that delivery can take.

    A video of a profile with generated titles is a reserve only when the
    ``titles`` table holds a non-empty title for its file stem. Fixed titles
    and photos need no stored title, so their callers pass
    ``needs_title=False`` and get the plain stock count.

    Args:
        connection: Open connection to the operational database.
        db_path: Operational database path, used to read the stored titles.
        profile_id: Profile identifier such as ``dating/profile_1``.
        needs_title: Require a non-empty stored title for every video.
        content_type: Media type to count; video by default.

    Returns:
        Number of available files attributed to the profile.
    """
    if not needs_title:
        row = connection.execute(
            """
            SELECT COUNT(*) FROM stock_items
            WHERE profile_id = ? AND content_type = ? AND delivered_at IS NULL
            """,
            (profile_id, content_type.value),
        ).fetchone()
        return 0 if row is None else int(row[0])
    rows = connection.execute(
        """
        SELECT path FROM stock_items
        WHERE profile_id = ? AND content_type = ? AND delivered_at IS NULL
        """,
        (profile_id, content_type.value),
    ).fetchall()
    hashes = [Path(str(row[0])).stem for row in rows]
    titles = load_titles(db_path, hashes)
    return sum(1 for sha256 in hashes if titles.get(sha256, "").strip())


def list_profile_stock_rows(
    connection: Connection,
    profile_id: str,
    content_type: ContentType = ContentType.VIDEO,
) -> list[tuple[str, str | None]]:
    """Return the stored rows of one profile and media type in path order.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_1``.
        content_type: Media type to list; video by default.

    Returns:
        ``(relative POSIX path, delivered_at)`` pairs attributed to the
        profile; ``delivered_at`` is ``None`` for undelivered stock.
    """
    rows = connection.execute(
        """
        SELECT path, delivered_at FROM stock_items
        WHERE profile_id = ? AND content_type = ?
        ORDER BY path
        """,
        (profile_id, content_type.value),
    ).fetchall()
    return [(str(row[0]), None if row[1] is None else str(row[1])) for row in rows]


def stock_path_exists(connection: Connection, path: str) -> bool:
    """Return whether a stock or uniqueization row already uses *path*.

    Args:
        connection: Open connection to the operational database.
        path: Relative POSIX stock path to check.

    Returns:
        ``True`` when either table holds the path.
    """
    row = connection.execute("SELECT 1 FROM stock_items WHERE path = ?", (path,)).fetchone()
    if row is not None:
        return True
    if not connection.has_table("stock_uniqueization"):
        return False
    row = connection.execute("SELECT 1 FROM stock_uniqueization WHERE path = ?", (path,)).fetchone()
    return row is not None


def move_profile_stock_row(
    connection: Connection,
    path: str,
    new_path: str,
    profile_id: str,
) -> None:
    """Move one stock row and its metadata to another path.

    The logical identity of a uniqueization copy is its ``copy_id``: only the
    path follows the file, so a split never reattributes or recomputes the
    copy. The ``content_id`` of the stock row and of its manifest also stay
    unchanged; only ``content_manifest.path`` moves with the file. Missing
    rows are tolerated, because metadata and stock are indexed separately.

    Args:
        connection: Open connection to the operational database.
        path: Previous relative POSIX path of the file.
        new_path: New relative POSIX path of the same file.
        profile_id: Profile id that now owns the stock row.
    """
    connection.execute(
        "UPDATE stock_items SET path = ?, profile_id = ? WHERE path = ?",
        (new_path, profile_id, path),
    )
    if connection.has_table("stock_uniqueization"):
        connection.execute(
            "UPDATE stock_uniqueization SET path = ? WHERE path = ?",
            (new_path, path),
        )
    if connection.has_table("content_manifest"):
        connection.execute(
            "UPDATE content_manifest SET path = ? WHERE path = ?",
            (new_path, path),
        )


def _params(
    item: StockFile, size: int, created_at: str
) -> tuple[str, str, str, str, str | None, int, str]:
    """Build the bound parameters of one upsert."""
    return (
        item.path.as_posix(),
        item.language,
        item.niche,
        item.content_type.value,
        item.profile_id,
        size,
        created_at,
    )


__all__ = [
    "content_ids",
    "count_ready",
    "delete_uniqueization",
    "get_uniqueization",
    "list_available",
    "list_profile_stock_rows",
    "load_uniqueization",
    "mark_delivered",
    "move_profile_stock_row",
    "prune_missing",
    "stock_path_exists",
    "upsert_item",
    "upsert_items",
    "upsert_uniqueization",
]
