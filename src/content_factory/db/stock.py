"""Database index of stock files and their delivery history."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path

from content_factory.db.connection import Connection
from content_factory.db.titles import load_titles
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.stock.layout import StockFile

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


def upsert_item(
    connection: Connection,
    item: StockFile,
    size: int,
    created_at: str,
) -> None:
    """Insert one stock file or refresh its mutable disk-backed fields.

    The delivery history is never overwritten: ``delivered_at`` and
    ``request_id`` keep their values, and an unknown profile id of a new scan
    does not erase a known one.

    Args:
        connection: Open connection to the operational database.
        item: Stock file whose ``path`` is the stored relative POSIX path.
        size: File size in bytes.
        created_at: ISO 8601 creation moment of the stored row.
    """
    connection.execute(_UPSERT, _params(item, size, created_at))


def upsert_items(
    connection: Connection,
    items: Iterable[tuple[StockFile, int, str]],
) -> None:
    """Insert or refresh many stock files in one batch.

    Args:
        connection: Open connection to the operational database.
        items: ``(file, size, created_at)`` rows of one synchronization pass.
    """
    connection.executemany(_UPSERT, [_params(*row) for row in items])


def prune_missing(connection: Connection, existing: set[str]) -> int:
    """Delete undelivered rows whose files are absent from the last scan.

    Delivered rows are history and stay even when their file is gone.

    Args:
        connection: Open connection to the operational database.
        existing: Relative POSIX paths found on disk.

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
    return removed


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
    "count_ready",
    "list_available",
    "mark_delivered",
    "prune_missing",
    "upsert_item",
    "upsert_items",
]
