"""Data retention of the supplier database: remove only terminal rows.

The operational database grows with every tick, so the collector removes rows
that can no longer be used: rejected and failed cards, delivered videos and
their delivery history, old closed cycles, finished flow runs and unused
queries. Only terminal rows are touched; a found, approved or running row, an
open cycle and any row with attempts stays. Rejected and failed cards keep
their dedup identifiers for 30 days, delivered cards for 180 days. A deletion
never removes a stock file: delivery owns the files, retention owns only the
database rows.

The cleanup runs at most once a day from :func:`cleanup_if_due`; it reads and
writes ``runtime_state.last_cleanup_at`` in the same transaction as the
deletions, so a failure leaves both the rows and the stamp untouched.
:func:`cleanup_safely` is the collector entry: it never raises, so a broken
database cannot stop the search window.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from loguru import logger

from content_factory.db.connection import connect, db_exists
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.database.port import Connection
from content_factory.services.production import uniq_retention

REJECTED_DAYS = 30
DELIVERED_DAYS = 180
CYCLES_DAYS = 90
FLOW_RUNS_DAYS = 30
UNUSED_QUERY_DAYS = 180
BATCH = 500
MAX_BATCHES = 20

_INTERVAL = timedelta(hours=24)

# ``downloads`` goes before ``videos``: the foreign key is checked on SQLite.
_REJECTED_DOWNLOADS = """
DELETE FROM downloads WHERE video_id IN (
    SELECT d.video_id
    FROM downloads AS d
    JOIN videos AS v ON v.video_id = d.video_id
    WHERE v.status IN ('rejected', 'failed') AND v.updated_at < ?
    LIMIT ?
)
"""

_REJECTED_VIDEOS = """
DELETE FROM videos WHERE video_id IN (
    SELECT v.video_id
    FROM videos AS v
    WHERE v.status IN ('rejected', 'failed')
      AND v.updated_at < ?
      AND NOT EXISTS (
          SELECT 1 FROM downloads AS d WHERE d.video_id = v.video_id
      )
    LIMIT ?
)
"""

_DELIVERED_PAIRS = """
SELECT d.video_id, s.path AS stock_path
FROM downloads AS d
JOIN videos AS v ON v.video_id = d.video_id
JOIN stock_items AS s ON s.path LIKE ? || d.sha256 || '.mp4'
WHERE v.status = 'downloaded'
  AND s.delivered_at IS NOT NULL
  AND s.delivered_at < ?
LIMIT ?
"""

_DELIVERED_STOCK = """
SELECT s.path
FROM stock_items AS s
WHERE s.delivered_at IS NOT NULL
  AND s.delivered_at < ?
  AND s.path > ?
  AND NOT EXISTS (
      SELECT 1
      FROM downloads AS d
      JOIN videos AS v ON v.video_id = d.video_id
      WHERE v.status = 'downloaded'
        AND s.path LIKE ? || d.sha256 || '.mp4'
  )
ORDER BY s.path
LIMIT ?
"""

_OLD_CYCLE_QUERIES = """
DELETE FROM supplier_cycle_queries
WHERE (cycle_id, language, query) IN (
    SELECT q.cycle_id, q.language, q.query
    FROM supplier_cycle_queries AS q
    JOIN supplier_cycles AS c ON c.id = q.cycle_id
    WHERE c.status IN ('closed', 'analysed')
      AND c.closed_at IS NOT NULL
      AND c.closed_at < ?
    LIMIT ?
)
"""

_OLD_CYCLES = """
DELETE FROM supplier_cycles WHERE id IN (
    SELECT c.id
    FROM supplier_cycles AS c
    WHERE c.status IN ('closed', 'analysed')
      AND c.closed_at IS NOT NULL
      AND c.closed_at < ?
      AND NOT EXISTS (
          SELECT 1 FROM supplier_cycle_queries AS q WHERE q.cycle_id = c.id
      )
    LIMIT ?
)
"""

_OLD_FLOW_RUNS = """
DELETE FROM flow_runs WHERE id IN (
    SELECT id
    FROM flow_runs
    WHERE finished_at IS NOT NULL AND status <> 'running' AND finished_at < ?
    LIMIT ?
)
"""

_UNUSED_QUERIES = """
DELETE FROM supplier_queries
WHERE (language, query) IN (
    SELECT q.language, q.query
    FROM supplier_queries AS q
    WHERE q.attempts = 0
      AND q.last_used_at IS NULL
      AND q.updated_at < ?
      AND NOT EXISTS (
          SELECT 1
          FROM supplier_cycle_queries AS cq
          JOIN supplier_cycles AS c ON c.id = cq.cycle_id
          WHERE c.status = 'open'
            AND cq.language = q.language
            AND cq.query = q.query
      )
    LIMIT ?
)
"""


@contextmanager
def _transaction(db_path: Path) -> Iterator[Connection]:
    """Open one cleanup transaction and translate driver errors."""
    try:
        connection = connect(db_path)
    except OSError as ex:
        raise SupplierError(f"не удалось открыть базу уборки {db_path}: {ex}") from ex
    try:
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def cleanup_if_due(db_path: Path, now: datetime) -> int:
    """Run the cleanup when the last one is at least 24 hours old.

    The due check, the deletions and the new ``last_cleanup_at`` stamp run in
    one transaction: a failed cleanup rolls everything back, so the next tick
    retries. A missing database is not an error and deletes nothing; an
    unparsable stamp is treated as absent and rewritten by this run.

    Args:
        db_path: Path to the operational database.
        now: Current aware UTC moment.

    Returns:
        Number of deleted rows; ``0`` when the cleanup is not due or the
        database does not exist.

    Raises:
        DatabaseError: The database is unreadable or a statement fails.
        SupplierError: The transaction cannot be opened.
    """
    if not db_exists(db_path):
        return 0
    moment = _as_utc(now)
    with _transaction(db_path) as connection:
        connection.execute(
            """
            INSERT INTO runtime_state (id, last_cleanup_at, updated_at)
            VALUES (1, NULL, ?)
            ON CONFLICT (id) DO NOTHING
            """,
            (moment.isoformat(),),
        )
        row = connection.execute(
            "SELECT last_cleanup_at FROM runtime_state WHERE id = 1"
        ).fetchone()
        stored = None if row is None else row["last_cleanup_at"]
        last = None if stored is None else str(stored)
        due = True
        if last is not None:
            try:
                due = moment - _parse_time(last) >= _INTERVAL
            except ValueError:
                due = True
        if not due:
            return 0
        if not _claim(connection, last=last, now=moment.isoformat()):
            return 0
        return _cleanup(connection, moment, db_path)


def cleanup_safely(db_path: Path, now: datetime) -> int:
    """Run :func:`cleanup_if_due`, turning a database failure into zero.

    Args:
        db_path: Path to the operational database.
        now: Current aware UTC moment.

    Returns:
        Number of deleted rows; ``0`` when the cleanup is not due or fails.
    """
    try:
        return cleanup_if_due(db_path, now)
    except (DatabaseError, SupplierError) as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Уборка базы не удалась, сбор продолжается"
        )
        return 0


def cleanup(db_path: Path, now: datetime) -> int:
    """Delete every row that is past its retention window.

    The deletions run in one transaction; the stamp of
    :func:`cleanup_if_due` is not written here.

    Args:
        db_path: Path to the operational database.
        now: Current aware UTC moment.

    Returns:
        Number of deleted rows.

    Raises:
        DatabaseError: The database is unreadable or a statement fails.
        SupplierError: The transaction cannot be opened.
    """
    moment = _as_utc(now)
    with _transaction(db_path) as connection:
        return _cleanup(connection, moment, db_path)


def _claim(connection: Connection, *, last: str | None, now: str) -> bool:
    """Write the stamp only when no parallel tick changed it since the read."""
    if last is None:
        condition = "last_cleanup_at IS NULL"
        params: tuple[object, ...] = ()
    else:
        condition = "last_cleanup_at = ?"
        params = (last,)
    cursor = connection.execute(
        f"UPDATE runtime_state SET last_cleanup_at = ? WHERE id = 1 AND {condition}",
        (now, *params),
    )
    return cursor.rowcount > 0


def _cleanup(connection: Connection, now: datetime, db_path: Path) -> int:
    """Delete terminal rows by threshold inside an open transaction.

    Every table gets at most :data:`MAX_BATCHES` batches per run. Rejected and
    delivered rows share the ``videos`` and ``downloads`` budgets, so one path
    cannot spend the whole allowance of the other.
    """
    deleted = 0
    data_dir = db_path.parent.parent
    rejected_before = _cutoff(now, REJECTED_DAYS)
    delivered_before = _cutoff(now, DELIVERED_DAYS)
    cycles_before = _cutoff(now, CYCLES_DAYS)
    runs_before = _cutoff(now, FLOW_RUNS_DAYS)
    unused_before = _cutoff(now, UNUSED_QUERY_DAYS)

    video_batches = MAX_BATCHES
    download_batches = MAX_BATCHES
    stock_batches = MAX_BATCHES

    removed, used = _delete_batches(
        connection, _REJECTED_DOWNLOADS, rejected_before, download_batches
    )
    deleted += removed
    download_batches -= used

    removed, used = _delete_batches(connection, _REJECTED_VIDEOS, rejected_before, video_batches)
    deleted += removed
    video_batches -= used

    removed, used = _delete_delivered(
        connection,
        delivered_before,
        data_dir=data_dir,
        video_batches=video_batches,
        download_batches=download_batches,
        stock_batches=stock_batches,
    )
    deleted += removed
    stock_batches -= used

    deleted += _delete_stock(connection, delivered_before, data_dir, stock_batches)
    deleted += _delete_batches(connection, _OLD_CYCLE_QUERIES, cycles_before, MAX_BATCHES)[0]
    deleted += _delete_batches(connection, _OLD_CYCLES, cycles_before, MAX_BATCHES)[0]
    deleted += _delete_batches(connection, _OLD_FLOW_RUNS, runs_before, MAX_BATCHES)[0]
    deleted += _delete_batches(connection, _UNUSED_QUERIES, unused_before, MAX_BATCHES)[0]
    deleted += uniq_retention.cleanup_in_transaction(connection, now)
    return deleted


def _delete_batches(
    connection: Connection,
    statement: str,
    cutoff: str,
    max_batches: int,
) -> tuple[int, int]:
    """Run a bounded ``LIMIT`` delete until the statement stops deleting rows.

    At most ``max_batches`` batches of :data:`BATCH` rows are removed per
    statement; the rest waits for the next daily cleanup.

    Returns:
        Number of deleted rows and number of batches that deleted any row.
    """
    deleted = 0
    batches = 0
    for _ in range(max_batches):
        cursor = connection.execute(statement, (cutoff, BATCH))
        affected = cursor.rowcount
        if affected <= 0:
            break
        deleted += affected
        batches += 1
        if affected < BATCH:
            break
    return deleted, batches


def _delete_delivered(
    connection: Connection,
    cutoff: str,
    *,
    data_dir: Path,
    video_batches: int,
    download_batches: int,
    stock_batches: int,
) -> tuple[int, int]:
    """Delete delivered downloads, their videos and stock rows as pairs.

    The download goes first because the foreign key points at the video, then
    the stock row returned by the pair query when its file is already gone.
    The next batch selects only pairs that are still complete, so a video
    without a delivered stock row is never touched. A spent budget leaves the
    remaining pairs for the next run.

    Returns:
        Number of deleted rows and number of batches used by every table.
    """
    deleted = 0
    used = 0
    limit = min(video_batches, download_batches, stock_batches)
    for _ in range(limit):
        rows = connection.execute(_DELIVERED_PAIRS, ("%", cutoff, BATCH)).fetchall()
        if not rows:
            break
        ids = list(dict.fromkeys(str(row["video_id"]) for row in rows))
        paths = list(
            dict.fromkeys(
                str(row["stock_path"])
                for row in rows
                if not (data_dir / str(row["stock_path"])).exists()
            )
        )
        id_placeholders = ", ".join("?" for _ in ids)
        deleted += connection.execute(
            f"DELETE FROM downloads WHERE video_id IN ({id_placeholders})",
            ids,
        ).rowcount
        deleted += connection.execute(
            f"DELETE FROM videos WHERE video_id IN ({id_placeholders})",
            ids,
        ).rowcount
        if paths:
            path_placeholders = ", ".join("?" for _ in paths)
            deleted += connection.execute(
                f"DELETE FROM stock_items WHERE path IN ({path_placeholders})",
                paths,
            ).rowcount
        used += 1
        if len(rows) < BATCH:
            break
    return deleted, used


def _delete_stock(
    connection: Connection,
    cutoff: str,
    data_dir: Path,
    max_batches: int,
) -> int:
    """Delete delivered stock rows whose file is gone, one page at a time.

    A delivered row whose file still exists stays: removing it would let the
    next stock synchronization insert the same file as available again. The
    path cursor keeps an existing file from being selected in every batch.
    """
    deleted = 0
    last_path = ""
    for _ in range(max_batches):
        rows = connection.execute(_DELIVERED_STOCK, (cutoff, last_path, "%", BATCH)).fetchall()
        if not rows:
            break
        paths = [str(row["path"]) for row in rows]
        missing = [path for path in paths if not (data_dir / path).exists()]
        if missing:
            placeholders = ", ".join("?" for _ in missing)
            deleted += connection.execute(
                f"DELETE FROM stock_items WHERE path IN ({placeholders})",
                missing,
            ).rowcount
        last_path = paths[-1]
        if len(paths) < BATCH:
            break
    return deleted


def _cutoff(now: datetime, days: int) -> str:
    """Return the ISO 8601 moment ``days`` before ``now``."""
    return (now - timedelta(days=days)).isoformat()


def _as_utc(value: datetime) -> datetime:
    """Return an aware UTC datetime, treating a naive one as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _parse_time(value: str) -> datetime:
    """Parse a stored ISO 8601 moment as an aware UTC datetime."""
    return _as_utc(datetime.fromisoformat(value))


__all__ = [
    "BATCH",
    "CYCLES_DAYS",
    "DELIVERED_DAYS",
    "FLOW_RUNS_DAYS",
    "MAX_BATCHES",
    "REJECTED_DAYS",
    "UNUSED_QUERY_DAYS",
    "cleanup",
    "cleanup_if_due",
]
