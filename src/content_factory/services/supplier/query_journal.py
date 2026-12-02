"""Journal of supplier search queries: seed, pick, attempts and funnel.

The language file is only a seed. Every query lives in ``supplier_queries``
with its status, attempt counter and cooldown, while the funnel is read from
``videos`` by the same language and query. Each public function opens its own
connection, like the supplier repository, so callers can use it from the
production loop without holding a transaction between stages.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.database.port import Connection
from content_factory.schemas.supplier.query import QueryStat
from content_factory.schemas.supplier.runtime import CycleQuery
from content_factory.services.supplier.query_state import (
    _ACTIVE,
    _clean_queries,
    _funnel,
    _state_updates,
    _statistics,
    _time_text,
    _to_datetime,
)


@contextmanager
def _journal(db_path: Path) -> Iterator[Connection]:
    """Open one journal transaction and translate driver errors."""
    try:
        connection = connect(db_path)
    except (OSError, DatabaseError) as ex:
        raise SupplierError(f"не удалось открыть журнал запросов: {ex}") from ex
    try:
        yield connection
        connection.commit()
    except DatabaseError as ex:
        connection.rollback()
        raise SupplierError(f"не удалось обновить журнал запросов: {ex}") from ex
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def sync_seed_queries(
    db_path: Path,
    language: str,
    queries: Sequence[str],
    now: datetime | str,
) -> None:
    """Insert seed queries the journal does not have yet.

    Existing rows are never touched: a query removed from the file keeps its
    status and counters.

    Args:
        db_path: Path to the operational database.
        language: Language code of the queries.
        queries: Seed queries read from ``<language>.txt``.
        now: Current UTC moment as a datetime or an ISO string.

    Raises:
        SupplierError: The journal cannot be written.
    """
    cleaned = _clean_queries(queries)
    if not cleaned:
        return
    moment = _time_text(now)
    with _journal(db_path) as connection:
        connection.executemany(
            """
            INSERT INTO supplier_queries (
                language, query, status, attempts, created_at, updated_at
            ) VALUES (?, ?, ?, 0, ?, ?)
            ON CONFLICT DO NOTHING
            """,
            [(language, query, _ACTIVE, moment, moment) for query in cleaned],
        )


def pick_queries(
    db_path: Path,
    language: str,
    limit: int,
    now: datetime | str,
) -> list[str]:
    """Return active queries ordered by score and last use.

    Cooling queries whose cooldown has not expired and retired queries are
    never returned.

    Args:
        db_path: Path to the operational database.
        language: Language code of the queries.
        limit: Maximum number of queries.
        now: Current UTC moment as a datetime or an ISO string.

    Returns:
        Query strings in selection order.

    Raises:
        SupplierError: The journal cannot be read.
    """
    if limit <= 0:
        return []
    moment = _time_text(now)
    with _journal(db_path) as connection:
        rows = connection.execute(
            """
            SELECT q.query
            FROM supplier_queries AS q
            LEFT JOIN (
                SELECT query,
                       SUM(CASE WHEN status = 'downloaded' THEN 1 ELSE 0 END) AS downloaded
                FROM videos
                WHERE language = ?
                GROUP BY query
            ) AS f ON f.query = q.query
            WHERE q.language = ?
              AND q.status = ?
              AND (q.cooldown_until IS NULL OR q.cooldown_until <= ?)
            ORDER BY (COALESCE(f.downloaded, 0) + 1.0) / (q.attempts + 2.0) DESC,
                     CASE WHEN q.last_used_at IS NULL THEN 0 ELSE 1 END,
                     q.last_used_at ASC,
                     q.query ASC
            LIMIT ?
            """,
            (language, language, _ACTIVE, moment, limit),
        ).fetchall()
    return [str(row["query"]) for row in rows]


def record_attempts(
    db_path: Path,
    language: str,
    queries: Sequence[str],
    now: datetime | str,
) -> None:
    """Increment the attempt counter of the executed queries.

    Args:
        db_path: Path to the operational database.
        language: Language code of the queries.
        queries: Queries that the finder actually ran.
        now: Current UTC moment as a datetime or an ISO string.

    Raises:
        SupplierError: The journal cannot be written.
    """
    cleaned = _clean_queries(queries)
    if not cleaned:
        return
    moment = _time_text(now)
    with _journal(db_path) as connection:
        connection.executemany(
            """
            UPDATE supplier_queries
            SET attempts = attempts + 1, last_used_at = ?, updated_at = ?
            WHERE language = ? AND query = ?
            """,
            [(moment, moment, language, query) for query in cleaned],
        )


def refresh_states(
    db_path: Path,
    language: str,
    now: datetime | str,
    *,
    cooldown_days: int,
    retire_after: int,
) -> None:
    """Recalculate statuses and cooldowns from the video funnel.

    A query that produced a downloaded video stays active. Two empty attempts
    put it into cooling for ``cooldown_days``; after the cooldown it gets one
    last chance, and ``retire_after`` empty attempts retire it.

    Args:
        db_path: Path to the operational database.
        language: Language code of the queries.
        now: Current UTC moment as a datetime or an ISO string.
        cooldown_days: Cooling pause in days.
        retire_after: Empty attempts after which a query is retired.

    Raises:
        SupplierError: The journal cannot be read or written.
    """
    moment = _to_datetime(now)
    with _journal(db_path) as connection:
        rows = connection.execute(
            """
            SELECT query, status, attempts, cooldown_until
            FROM supplier_queries
            WHERE language = ?
            """,
            (language,),
        ).fetchall()
        if not rows:
            return
        funnel = _funnel(connection, language)
        updates = _state_updates(rows, language, funnel, moment, cooldown_days, retire_after)
        if updates:
            connection.executemany(
                """
                UPDATE supplier_queries
                SET status = ?, cooldown_until = ?, updated_at = ?
                WHERE language = ? AND query = ?
                """,
                updates,
            )


def query_stats(db_path: Path, language: str) -> list[QueryStat]:
    """Return every journal query with its funnel and score.

    Args:
        db_path: Path to the operational database.
        language: Language code of the queries.

    Returns:
        Statistics ordered by score descending, then by query.

    Raises:
        SupplierError: The journal cannot be read.
    """
    with _journal(db_path) as connection:
        rows = connection.execute(
            """
            SELECT query, status, attempts, cooldown_until
            FROM supplier_queries
            WHERE language = ?
            """,
            (language,),
        ).fetchall()
        funnel = _funnel(connection, language)
    return _statistics(language, rows, funnel)


def recent_queries(db_path: Path, language: str, limit: int) -> list[str]:
    """Return the most recently used queries of one language.

    The order is by ``last_used_at`` descending; queries that were never used
    go last, ordered by creation time. This is the generator context, not the
    selection order: a high score does not make a query recent.

    Args:
        db_path: Path to the operational database.
        language: Language code of the queries.
        limit: Maximum number of queries.

    Returns:
        Queries from the most recently used to the least recent one.

    Raises:
        SupplierError: The journal cannot be read.
    """
    if limit <= 0:
        return []
    with _journal(db_path) as connection:
        rows = connection.execute(
            """
            SELECT query
            FROM supplier_queries
            WHERE language = ?
            ORDER BY CASE WHEN last_used_at IS NULL THEN 1 ELSE 0 END,
                     last_used_at DESC,
                     created_at DESC,
                     query ASC
            LIMIT ?
            """,
            (language, limit),
        ).fetchall()
    return [str(row["query"]) for row in rows]


def next_cycle_queries(
    db_path: Path,
    now: datetime | str,
    limit: int | None,
) -> list[CycleQuery]:
    """Return the unstarted queries of the oldest open cycle.

    A query is unstarted while ``started_at`` is ``NULL``: a query that already
    ran is never offered again, and a query of a closed cycle waits for the
    cycle analysis. Only cycles opened at or before ``now`` are eligible.

    Args:
        db_path: Path to the operational database.
        now: Current UTC moment as a datetime or an ISO string.
        limit: Maximum number of queries; ``None`` returns every unstarted
            query of the cycle so the caller can count the whole remainder.

    Returns:
        Planned queries ordered by cycle, position and text.

    Raises:
        SupplierError: The journal cannot be read.
    """
    if limit is not None and limit <= 0:
        return []
    moment = _time_text(now)
    sql = """
        WITH current AS (
            SELECT id
            FROM supplier_cycles
            WHERE status = 'open'
              AND opened_at <= ?
            ORDER BY opened_at ASC, id ASC
            LIMIT 1
        )
        SELECT q.cycle_id, q.language, q.query, q.position
        FROM supplier_cycle_queries AS q
        JOIN current AS c ON c.id = q.cycle_id
        WHERE q.started_at IS NULL
        ORDER BY COALESCE(q.position, 0) ASC, q.query ASC
    """
    params: tuple[object, ...] = (moment,)
    if limit is not None:
        sql += " LIMIT ?"
        params += (limit,)
    with _journal(db_path) as connection:
        rows = connection.execute(sql, params).fetchall()
    return [
        CycleQuery(
            cycle_id=int(row["cycle_id"]),
            language=str(row["language"]),
            query=str(row["query"]),
            position=None if row["position"] is None else int(row["position"]),
            started_at=None,
            finished_at=None,
            links=0,
            dups=0,
            stored=0,
            browser_seconds=0.0,
            stop_reason=None,
        )
        for row in rows
    ]


def record_cycle_query(
    db_path: Path,
    query: CycleQuery,
    *,
    started_at: datetime | str,
    now: datetime | str,
    links: int,
    dups: int,
    stored: int,
    browser_seconds: float,
    stop_reason: str,
) -> None:
    """Write the run of one cycle query into its planned row.

    Args:
        db_path: Path to the operational database.
        query: Planned query whose counters are written.
        started_at: Moment the query started.
        now: Moment the query finished, stored as ``finished_at``.
        links: Cards the query saw.
        dups: Cards already known by video id.
        stored: New rows the query inserted.
        browser_seconds: Monotonic duration of the query.
        stop_reason: Why the query stopped.

    Raises:
        SupplierError: The row is missing or the journal cannot be written.
    """
    with _journal(db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE supplier_cycle_queries
            SET started_at = ?, finished_at = ?, links = ?, dups = ?, stored = ?,
                browser_seconds = ?, stop_reason = ?
            WHERE cycle_id = ? AND language = ? AND query = ?
            """,
            (
                _time_text(started_at),
                _time_text(now),
                links,
                dups,
                stored,
                browser_seconds,
                stop_reason,
                query.cycle_id,
                query.language,
                query.query,
            ),
        )
        if cursor.rowcount == 0:
            raise SupplierError(f"запрос цикла не найден: {query.cycle_id}/{query.query}")


__all__ = [
    "next_cycle_queries",
    "pick_queries",
    "query_stats",
    "recent_queries",
    "record_attempts",
    "record_cycle_query",
    "refresh_states",
    "sync_seed_queries",
]
