"""Persistence of generated video titles."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast

from loguru import logger

from content_factory.db.connection import Connection, connect_readonly, db_exists
from content_factory.db.errors import DatabaseError

_BATCH_SIZE = 500

_COLUMNS = "sha256, failures, first_failed_at, last_failed_at, last_error"


@dataclass(frozen=True, slots=True)
class TitleFailureRow:
    """One ``title_failures`` row exactly as stored."""

    sha256: str
    failures: int
    first_failed_at: str
    last_failed_at: str
    last_error: str


def load_titles(db_path: Path, hashes: Sequence[str]) -> dict[str, str]:
    """Read non-empty titles of downloaded files by their SHA-256.

    A missing database, a database without the titles table or an unreadable
    database must not stop the flow: the caller treats every file as untitled.

    Args:
        db_path: Path to the operational SQLite database.
        hashes: SHA-256 file names without the ``.mp4`` suffix.

    Returns:
        Mapping from SHA-256 to the stored title.
    """
    if not hashes or not db_exists(db_path):
        return {}
    titles: dict[str, str] = {}
    try:
        connection = connect_readonly(db_path)
        try:
            for start in range(0, len(hashes), _BATCH_SIZE):
                batch = list(hashes[start : start + _BATCH_SIZE])
                titles.update(_load_batch(connection, batch))
        finally:
            connection.close()
    except (OSError, DatabaseError) as ex:
        _log_read_error(ex)
        return {}
    return titles


def save_title(
    conn: Connection,
    sha256: str,
    title: str,
    norm: str,
    created_at: str,
    *,
    commit: bool = True,
) -> bool:
    """Insert one title unless its hash or normalized key is already taken.

    Args:
        conn: Open connection to the operational database.
        sha256: SHA-256 file name without the ``.mp4`` suffix.
        title: Cleaned title text.
        norm: Normalized uniqueness key of the title.
        created_at: ISO 8601 creation moment.
        commit: Whether to commit the transaction immediately.

    Returns:
        ``True`` when the row was actually inserted.
    """
    cursor = conn.execute(
        """
        INSERT INTO titles (sha256, title, norm, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT DO NOTHING
        """,
        (sha256, title, norm, created_at),
    )
    if commit:
        conn.commit()
    return cursor.rowcount > 0


def record_failure(
    connection: Connection,
    sha256: str,
    error: str,
    *,
    now: datetime | str,
) -> int:
    """Increment the failure streak of one stock file and return it.

    The first failure keeps its moment; every next failure refreshes only the
    last moment and the error text. The row is committed before the caller
    moves to the next file, so a later crash keeps the observed streak.

    Args:
        connection: Open connection to the operational database.
        sha256: SHA-256 file name without the ``.mp4`` suffix.
        error: Human-readable reason of the failed pass.
        now: Moment of the failure, aware datetime or ISO 8601 text.

    Returns:
        Number of consecutive failures recorded for the file.
    """
    moment = now.isoformat() if isinstance(now, datetime) else now
    connection.execute(
        """
        INSERT INTO title_failures (
            sha256, failures, first_failed_at, last_failed_at, last_error
        ) VALUES (?, 1, ?, ?, ?)
        ON CONFLICT(sha256) DO UPDATE SET
            failures = title_failures.failures + 1,
            last_failed_at = excluded.last_failed_at,
            last_error = excluded.last_error
        """,
        (sha256, moment, moment, error),
    )
    row = connection.execute(
        "SELECT failures FROM title_failures WHERE sha256 = ?",
        (sha256,),
    ).fetchone()
    connection.commit()
    return 0 if row is None else int(row[0])


def clear_failure(connection: Connection, sha256: str) -> None:
    """Drop the failure streak of a file that was titled successfully.

    Args:
        connection: Open connection to the operational database.
        sha256: SHA-256 file name without the ``.mp4`` suffix.
    """
    connection.execute("DELETE FROM title_failures WHERE sha256 = ?", (sha256,))
    connection.commit()


def list_failures(connection: Connection) -> list[TitleFailureRow]:
    """Return every stored failure streak in SHA-256 order."""
    rows = connection.execute(f"SELECT {_COLUMNS} FROM title_failures ORDER BY sha256").fetchall()
    return [
        TitleFailureRow(
            sha256=str(row["sha256"]),
            failures=int(row["failures"]),
            first_failed_at=str(row["first_failed_at"]),
            last_failed_at=str(row["last_failed_at"]),
            last_error=str(row["last_error"]),
        )
        for row in rows
    ]


def prune_failures(connection: Connection, existing: set[str]) -> int:
    """Delete failure streaks of files that are gone from the stock.

    Args:
        connection: Open connection to the operational database.
        existing: SHA-256 file names found on disk in the last scan.

    Returns:
        Number of deleted rows.
    """
    rows = connection.execute("SELECT sha256 FROM title_failures").fetchall()
    missing = [str(row[0]) for row in rows if str(row[0]) not in existing]
    removed = 0
    for start in range(0, len(missing), _BATCH_SIZE):
        batch = missing[start : start + _BATCH_SIZE]
        placeholders = ", ".join("?" for _ in batch)
        cursor = connection.execute(
            f"DELETE FROM title_failures WHERE sha256 IN ({placeholders})",
            batch,
        )
        removed += cursor.rowcount
    connection.commit()
    return removed


def recent_titles(db_path: Path, limit: int = 40) -> tuple[str, ...]:
    """Read the newest titles, newest first.

    Args:
        db_path: Path to the operational SQLite database.
        limit: Maximum number of titles to return.

    Returns:
        Stored titles, newest first; empty when the database or table is absent.
    """
    if limit <= 0 or not db_exists(db_path):
        return ()
    try:
        connection = connect_readonly(db_path)
        try:
            rows = connection.execute(
                """
                SELECT title FROM titles
                WHERE title <> ''
                ORDER BY created_at DESC, sha256 DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        finally:
            connection.close()
    except (OSError, DatabaseError) as ex:
        _log_read_error(ex)
        return ()
    return tuple(str(row["title"]) for row in rows)


def _load_batch(connection: Connection, hashes: Sequence[str]) -> dict[str, str]:
    """Read one batch of titles, one placeholder per hash."""
    placeholders = ", ".join("?" for _ in hashes)
    rows = connection.execute(
        f"""
        SELECT sha256, title FROM titles
        WHERE sha256 IN ({placeholders}) AND title <> ''
        """,
        list(hashes),
    ).fetchall()
    return {str(row["sha256"]): cast(str, row["title"]) for row in rows}


def _log_read_error(error: Exception) -> None:
    """Log an unreadable titles database without stopping the caller."""
    logger.bind(error=error, error_type=type(error).__name__).warning(
        "Не удалось прочитать названия видео"
    )


__all__ = [
    "TitleFailureRow",
    "clear_failure",
    "list_failures",
    "load_titles",
    "prune_failures",
    "recent_titles",
    "record_failure",
    "save_title",
]
