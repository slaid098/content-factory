"""Lifecycle of supplier cycles: open, close, funnel and stale timeout.

A cycle is one batch of search queries plus every card those queries stored.
The collector reads the planned queries, filter and download move the cards,
and this module decides when the batch is finished: every query ran and every
card reached a terminal status. A cycle that stays open for a day while the
step had the right to work is closed by the fuse, and its cards become
``rejected`` with ``cycle_timeout`` so they never block the stock forever.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.database.port import Connection, Row
from content_factory.schemas.supplier.runtime import CycleFunnel, SupplierCycle
from content_factory.schemas.supplier.video import (
    STATUS_APPROVED,
    STATUS_DOWNLOADED,
    STATUS_FAILED,
    STATUS_FOUND,
    STATUS_REJECTED,
)
from content_factory.services.supplier.query_state import (
    _clean_queries,
    _parse_time,
    _time_text,
    _to_datetime,
)

CYCLE_TIMEOUT_HOURS = 24
_TERMINAL_STATUSES = (STATUS_DOWNLOADED, STATUS_REJECTED, STATUS_FAILED)
_NON_TERMINAL_FILTER = "status NOT IN (?, ?, ?)"
_CYCLE_OPEN = "open"
_CYCLE_CLOSED = "closed"
_CYCLE_ANALYSED = "analysed"


@contextmanager
def _transaction(db_path: Path) -> Iterator[Connection]:
    """Open one cycle transaction and translate driver errors."""
    try:
        connection = connect(db_path)
    except (OSError, DatabaseError) as ex:
        raise SupplierError(f"не удалось открыть журнал циклов: {ex}") from ex
    try:
        yield connection
        connection.commit()
    except DatabaseError as ex:
        connection.rollback()
        raise SupplierError(f"не удалось обновить журнал циклов: {ex}") from ex
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def open_cycle(
    db_path: Path,
    language: str,
    queries: Sequence[str],
    *,
    now: datetime | str,
) -> int:
    """Open one cycle with a non-empty, repeated-free batch of queries.

    The queries also enter the journal as active rows when they are new, so
    the cycle is self-contained: every planned query already has its counters
    before the collector runs.

    Args:
        db_path: Path to the operational database.
        language: Language code of the queries.
        queries: Queries planned for the cycle.
        now: Moment the cycle opens.

    Returns:
        Identifier of the new cycle.

    Raises:
        SupplierError: The batch is empty or the cycle cannot be written.
    """
    cleaned = _clean_queries(queries)
    if not cleaned:
        raise SupplierError("цикл без запросов не открывается")
    moment = _time_text(now)
    with _transaction(db_path) as connection:
        row = connection.execute(
            """
            INSERT INTO supplier_cycles (language, opened_at, status, updated_at)
            VALUES (?, ?, 'open', ?)
            RETURNING id
            """,
            (language, moment, moment),
        ).fetchone()
        if row is None:  # pragma: no cover - every supported backend returns the id
            raise SupplierError("база не вернула id нового цикла")
        cycle_id = int(row["id"])
        connection.executemany(
            """
            INSERT INTO supplier_queries (
                language, query, status, attempts, created_at, updated_at
            ) VALUES (?, ?, 'active', 0, ?, ?)
            ON CONFLICT DO NOTHING
            """,
            [(language, query, moment, moment) for query in cleaned],
        )
        connection.executemany(
            """
            INSERT INTO supplier_cycle_queries (cycle_id, language, query, position)
            VALUES (?, ?, ?, ?)
            """,
            [(cycle_id, language, query, position) for position, query in enumerate(cleaned, 1)],
        )
    return cycle_id


def open_cycles(db_path: Path) -> list[SupplierCycle]:
    """Return every cycle that is still open, oldest first.

    Args:
        db_path: Path to the operational database.

    Returns:
        Open cycles ordered by opening moment and id.

    Raises:
        SupplierError: The journal cannot be read.
    """
    with _transaction(db_path) as connection:
        rows = connection.execute(
            """
            SELECT id, language, opened_at, closed_at, analysed_at, status, updated_at
            FROM supplier_cycles
            WHERE status = 'open'
            ORDER BY opened_at ASC, id ASC
            """
        ).fetchall()
    return [_row_to_cycle(row) for row in rows]


def ready_cycles(db_path: Path) -> list[SupplierCycle]:
    """Return open cycles whose queries ran and whose videos are terminal.

    A cycle without planned queries is never ready: the invariant says such a
    cycle does not open, and a legacy row must not close itself silently. A
    card in ``found`` or ``approved`` still waits for the filter or download,
    so it keeps its cycle open.

    Args:
        db_path: Path to the operational database.

    Returns:
        Ready cycles ordered by opening moment and id.

    Raises:
        SupplierError: The journal cannot be read.
    """
    with _transaction(db_path) as connection:
        rows = connection.execute(
            """
            SELECT c.id, c.language, c.opened_at, c.closed_at, c.analysed_at,
                   c.status, c.updated_at
            FROM supplier_cycles AS c
            WHERE c.status = 'open'
              AND EXISTS (
                  SELECT 1 FROM supplier_cycle_queries AS q WHERE q.cycle_id = c.id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM supplier_cycle_queries AS q
                  WHERE q.cycle_id = c.id AND q.finished_at IS NULL
              )
              AND NOT EXISTS (
                  SELECT 1 FROM videos AS v
                  WHERE v.cycle_id = c.id AND v.status IN (?, ?)
              )
            ORDER BY c.opened_at ASC, c.id ASC
            """,
            (STATUS_FOUND, STATUS_APPROVED),
        ).fetchall()
    return [_row_to_cycle(row) for row in rows]


def close_cycle(
    db_path: Path,
    cycle_id: int,
    *,
    now: datetime | str,
    reject_reason: str | None = None,
) -> bool:
    """Close one open cycle and, with a reason, reject its leftover cards.

    Only cards whose ``cycle_id`` is this cycle are touched; a video of
    another cycle keeps its status and reason.

    Args:
        db_path: Path to the operational database.
        cycle_id: Cycle to close.
        now: Moment the cycle closes.
        reject_reason: When set, non-terminal cards of the cycle become
            ``rejected`` with this reason; the timeout fuse uses it.

    Returns:
        ``True`` when the cycle was open and is now closed.

    Raises:
        SupplierError: The journal cannot be written.
    """
    moment = _time_text(now)
    with _transaction(db_path) as connection:
        if reject_reason is not None:
            connection.execute(
                f"""
                UPDATE videos
                SET status = ?, reject_reason = ?, description = '', updated_at = ?
                WHERE cycle_id = ? AND {_NON_TERMINAL_FILTER}
                """,
                (STATUS_REJECTED, reject_reason, moment, cycle_id, *_TERMINAL_STATUSES),
            )
        cursor = connection.execute(
            """
            UPDATE supplier_cycles
            SET status = ?, closed_at = ?, updated_at = ?
            WHERE id = ? AND status = ?
            """,
            (_CYCLE_CLOSED, moment, moment, cycle_id, _CYCLE_OPEN),
        )
        return int(cursor.rowcount) > 0


def expired_cycles(
    db_path: Path,
    now: datetime | str,
    *,
    pause_start: datetime | None = None,
    pause_end: datetime | None = None,
) -> list[SupplierCycle]:
    """Return open cycles active for more than :data:`CYCLE_TIMEOUT_HOURS`.

    The age skips the part of the window covered by a stored step pause, so a
    cycle does not die while the step was not allowed to work. The caller
    applies the fuse only when the tick itself has the right to work.

    Args:
        db_path: Path to the operational database.
        now: Current moment.
        pause_start: Moment the stored pause was set.
        pause_end: Stored pause end; the passed part is subtracted.

    Returns:
        Cycles older than the fuse, oldest first.

    Raises:
        SupplierError: The journal cannot be read.
    """
    moment = _time_text(now)
    current = _to_datetime(moment)
    with _transaction(db_path) as connection:
        rows = connection.execute(
            """
            SELECT id, language, opened_at, closed_at, analysed_at, status, updated_at
            FROM supplier_cycles
            WHERE status = 'open' AND opened_at IS NOT NULL
            ORDER BY opened_at ASC, id ASC
            """,
            (),
        ).fetchall()
    timeout = timedelta(hours=CYCLE_TIMEOUT_HOURS)
    expired: list[SupplierCycle] = []
    for row in rows:
        opened_at = _parse_time(row["opened_at"])
        if opened_at is None:  # pragma: no cover - guarded by the query
            continue
        age = current - opened_at - _pause_overlap(opened_at, current, pause_start, pause_end)
        if age > timeout:
            expired.append(_row_to_cycle(row))
    return expired


def cycle_funnel(db_path: Path, cycle_id: int) -> CycleFunnel:
    """Return the counters of one cycle.

    Args:
        db_path: Path to the operational database.
        cycle_id: Cycle whose counters are read.

    Returns:
        Planned and executed queries, card counters and browser time.

    Raises:
        SupplierError: The cycle is missing or the journal cannot be read.
    """
    with _transaction(db_path) as connection:
        return _cycle_funnel(connection, cycle_id)


def cycle_history(db_path: Path, limit: int = 20) -> list[CycleFunnel]:
    """Return funnels of recent finished cycles, newest first.

    Cycles without a single executed query are skipped: a legacy row without
    planned queries must not count as a production cycle.

    Args:
        db_path: Path to the operational database.
        limit: Maximum number of funnels.

    Returns:
        Funnels ordered by closing moment and id, newest first.

    Raises:
        SupplierError: The journal cannot be read.
    """
    if limit <= 0:
        return []
    with _transaction(db_path) as connection:
        rows = connection.execute(
            """
            SELECT c.id
            FROM supplier_cycles AS c
            WHERE c.status IN ('closed', 'analysed')
              AND EXISTS (
                  SELECT 1 FROM supplier_cycle_queries AS q
                  WHERE q.cycle_id = c.id AND q.finished_at IS NOT NULL
              )
            ORDER BY COALESCE(c.closed_at, c.opened_at) DESC, c.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [_cycle_funnel(connection, int(row["id"])) for row in rows]


def zero_streak(funnels: Sequence[CycleFunnel], limit: int = 3) -> int:
    """Count consecutive newest cycles without a downloaded video.

    A cycle whose every executed query stopped by ``extraction_drift`` is not
    a production result: it neither increases the streak nor breaks it, and
    it does not take a slot from the real empty cycles behind it. Mixed
    cycles still count as empty, so a drift query cannot hide real zero
    production.

    Args:
        funnels: Funnels from :func:`cycle_history`, newest first.
        limit: Longest streak the caller cares about.

    Returns:
        Number of leading cycles with zero downloads, at most ``limit``.
    """
    streak = 0
    for funnel in funnels:
        if funnel.downloaded > 0:
            break
        if funnel.drifts > 0 and funnel.drifts >= funnel.executed:
            continue
        streak += 1
        if streak >= limit:
            break
    return streak


def _cycle_funnel(connection: Connection, cycle_id: int) -> CycleFunnel:
    """Read one funnel inside an open transaction."""
    row = connection.execute(
        """
        SELECT c.id, c.language, c.status, c.opened_at, c.closed_at,
               (SELECT COUNT(*) FROM supplier_cycle_queries AS q
                WHERE q.cycle_id = c.id) AS queries,
               (SELECT COUNT(*) FROM supplier_cycle_queries AS q
                WHERE q.cycle_id = c.id AND q.finished_at IS NOT NULL) AS executed,
               (SELECT COUNT(*) FROM supplier_cycle_queries AS q
                WHERE q.cycle_id = c.id
                  AND q.stop_reason = 'extraction_drift') AS drifts,
               (SELECT COALESCE(SUM(q.links), 0) FROM supplier_cycle_queries AS q
                WHERE q.cycle_id = c.id) AS links,
               (SELECT COALESCE(SUM(q.dups), 0) FROM supplier_cycle_queries AS q
                WHERE q.cycle_id = c.id) AS dups,
               (SELECT COALESCE(SUM(q.stored), 0) FROM supplier_cycle_queries AS q
                WHERE q.cycle_id = c.id) AS stored,
               (SELECT COALESCE(SUM(q.browser_seconds), 0) FROM supplier_cycle_queries AS q
                WHERE q.cycle_id = c.id) AS browser_seconds,
               (SELECT COUNT(*) FROM videos AS v WHERE v.cycle_id = c.id) AS found,
               (SELECT COUNT(*) FROM videos AS v
                WHERE v.cycle_id = c.id AND v.status IN (?, ?)) AS approved,
               (SELECT COUNT(*) FROM videos AS v
                WHERE v.cycle_id = c.id AND v.status = ?) AS downloaded
        FROM supplier_cycles AS c
        WHERE c.id = ?
        """,
        (STATUS_APPROVED, STATUS_DOWNLOADED, STATUS_DOWNLOADED, cycle_id),
    ).fetchone()
    if row is None:
        raise SupplierError(f"цикл не найден: {cycle_id}")
    return CycleFunnel(
        cycle_id=int(row["id"]),
        language=None if row["language"] is None else str(row["language"]),
        status=None if row["status"] is None else str(row["status"]),
        opened_at=_parse_time(row["opened_at"]),
        closed_at=_parse_time(row["closed_at"]),
        queries=int(row["queries"]),
        executed=int(row["executed"]),
        drifts=int(row["drifts"]),
        links=int(row["links"]),
        dups=int(row["dups"]),
        stored=int(row["stored"]),
        found=int(row["found"]),
        approved=int(row["approved"]),
        downloaded=int(row["downloaded"]),
        browser_seconds=float(row["browser_seconds"]),
    )


def _pause_overlap(
    opened_at: datetime,
    now: datetime,
    pause_start: datetime | None,
    pause_end: datetime | None,
) -> timedelta:
    """Return the part of ``[opened_at, now]`` covered by the stored pause."""
    if pause_start is None or pause_end is None:
        return timedelta(0)
    start = max(opened_at, pause_start.astimezone(UTC))
    end = min(now, pause_end.astimezone(UTC))
    return end - start if end > start else timedelta(0)


def _row_to_cycle(row: Row) -> SupplierCycle:
    """Build a cycle from one selected row."""
    return SupplierCycle(
        id=int(row["id"]),
        language=None if row["language"] is None else str(row["language"]),
        opened_at=_parse_time(row["opened_at"]),
        closed_at=_parse_time(row["closed_at"]),
        analysed_at=_parse_time(row["analysed_at"]),
        status=None if row["status"] is None else str(row["status"]),
        updated_at=_parse_time(row["updated_at"]),
    )


__all__ = [
    "CYCLE_TIMEOUT_HOURS",
    "close_cycle",
    "cycle_funnel",
    "cycle_history",
    "expired_cycles",
    "open_cycle",
    "open_cycles",
    "ready_cycles",
    "zero_streak",
]
