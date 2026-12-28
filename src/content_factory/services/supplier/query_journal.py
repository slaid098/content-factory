"""Journal of supplier search queries: seed, pick, attempts and funnel.

The language file is only a seed. Every query lives in ``supplier_queries``
with its status, attempt counter and cooldown, while the funnel is read from
``videos`` by the same language and query. Each public function opens its own
connection, like the supplier repository, so callers can use it from the
production loop without holding a transaction between stages.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.database.port import Connection
from content_factory.schemas.supplier.query import QueryPerformance, QueryRun, QueryStat
from content_factory.schemas.supplier.runtime import CycleFunnel, CycleQuery
from content_factory.schemas.supplier.video import STATUS_DOWNLOADED
from content_factory.services.supplier.cycles import (
    _CYCLE_ANALYSED,
    _CYCLE_CLOSED,
    _cycle_funnel,
)
from content_factory.services.supplier.query_state import (
    _ACTIVE,
    CYCLE_KEEP,
    ZERO_CYCLE_KEEP,
    _clean_queries,
    _Funnel,
    _funnel,
    _performance,
    _policy_updates,
    _rank,
    _state_updates,
    _statistics,
    _survivor_queries,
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


def _cycle_filters(
    languages: tuple[str, ...] | None,
    cycle_id: int | None,
) -> tuple[str, str, tuple[object, ...]]:
    """Return the cycle-id and language SQL filters with their parameters."""
    cycle_filter = ""
    cycle_params: tuple[object, ...] = ()
    if cycle_id is not None:
        cycle_filter = "AND id = ?"
        cycle_params = (cycle_id,)
    language_filter = ""
    language_params: tuple[object, ...] = ()
    if languages is not None:
        placeholders = ", ".join("?" for _ in languages)
        language_filter = f"AND language IN ({placeholders})"
        language_params = languages
    return cycle_filter, language_filter, (*cycle_params, *language_params)


def next_cycle_queries(
    db_path: Path,
    now: datetime | str,
    limit: int | None,
    *,
    languages: Collection[str] | None = None,
    cycle_id: int | None = None,
) -> list[CycleQuery]:
    """Return the unstarted queries of the oldest eligible open cycle.

    A query is unstarted while ``started_at`` is ``NULL``: a query that already
    ran is never offered again, and a query of a closed cycle waits for the
    cycle analysis. Only cycles opened at or before ``now`` are eligible.
    ``languages`` limits the cycle to languages that still have a production
    deficit, so a saturated language cannot keep the browser busy while
    another language waits for its turn. ``cycle_id`` selects one open cycle
    explicitly, which lets the collector finish a later cycle of the same
    language when the oldest one has no unstarted queries left.

    Args:
        db_path: Path to the operational database.
        now: Current UTC moment as a datetime or an ISO string.
        limit: Maximum number of queries; ``None`` returns every unstarted
            query of the cycle so the caller can count the whole remainder.
        languages: Languages that may supply the cycle; ``None`` keeps every
            language. An empty collection returns no query.
        cycle_id: Open cycle to read; ``None`` keeps the oldest eligible one.

    Returns:
        Planned queries ordered by cycle, position and text.

    Raises:
        SupplierError: The journal cannot be read.
    """
    if limit is not None and limit <= 0:
        return []
    allowed = None if languages is None else tuple(languages)
    if allowed is not None and not allowed:
        return []
    moment = _time_text(now)
    cycle_filter, language_filter, filters = _cycle_filters(allowed, cycle_id)
    sql = f"""
        WITH current AS (
            SELECT id
            FROM supplier_cycles
            WHERE status = 'open'
              AND opened_at <= ?
              {cycle_filter}
              {language_filter}
            ORDER BY opened_at ASC, id ASC
            LIMIT 1
        )
        SELECT q.cycle_id, q.language, q.query, q.position
        FROM supplier_cycle_queries AS q
        JOIN current AS c ON c.id = q.cycle_id
        WHERE q.started_at IS NULL
        ORDER BY COALESCE(q.position, 0) ASC, q.query ASC
    """
    params: tuple[object, ...] = (moment, *filters)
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


def cycle_stats(db_path: Path, language: str) -> list[QueryPerformance]:
    """Return the fresh-yield performance of every journal query.

    Attempts, links, duplicates, stored cards and browser time come from the
    cycle runs, while found, approved and downloaded counters come from the
    video funnel. A run stopped by a network error is ignored: the topic is
    not at fault, so the failure neither lowers the reward nor starts a
    cooldown.

    Args:
        db_path: Path to the operational database.
        language: Language code of the queries.

    Returns:
        Statistics ordered by reward and stored cards, descending.

    Raises:
        SupplierError: The journal cannot be read.
    """
    with _journal(db_path) as connection:
        rows = connection.execute(
            """
            SELECT query, status, attempts, last_used_at, cooldown_until
            FROM supplier_queries
            WHERE language = ?
            """,
            (language,),
        ).fetchall()
        runs = _cycle_runs(connection, language)
        funnels = _video_funnels(connection, language)
        rejections = _rejection_funnels(connection, language)
    stats = [
        _performance(
            language,
            row,
            runs.get(str(row["query"]), []),
            funnels.get(str(row["query"]), _Funnel()),
            rejections.get(str(row["query"]), ()),
        )
        for row in rows
    ]
    stats.sort(key=lambda item: (-item.reward, -item.stored, item.query))
    return stats


def rank_queries(stats: Sequence[QueryPerformance], limit: int) -> list[str]:
    """Pick active queries by reward and keep one research slot for a fresh one.

    Args:
        stats: Cycle statistics from :func:`cycle_stats`.
        limit: How many queries the batch needs.

    Returns:
        Query strings of the batch in ranking order.
    """
    return _rank(stats, limit)


def select_survivors(stats: Sequence[QueryPerformance], keep: int) -> list[str]:
    """Pick the active queries the next cycle keeps.

    Args:
        stats: Cycle statistics from :func:`cycle_stats`.
        keep: How many judged queries may survive together with the unjudged
            ones.

    Returns:
        Query strings: the best judged queries by recent reward, approved and
        stored cards, then every query with fewer than two attempts. When the
        unjudged queries alone exceed ``keep``, all of them are returned.
    """
    return _survivor_queries(stats, keep)


def apply_query_policy(
    db_path: Path,
    language: str,
    now: datetime | str,
    *,
    cooldown_days: int,
) -> tuple[str, ...]:
    """Update statuses and cooldowns from the newest cycle output.

    A query that has finished a new run is judged together with the rest of
    the language: the survivors stay active, the rest cool down for
    ``cooldown_days``. A query with fewer than two attempts is never judged.
    An expired cooldown gives the query another chance. No query is retired.

    Args:
        db_path: Path to the operational database.
        language: Language code of the queries.
        now: Current UTC moment as a datetime or an ISO string.
        cooldown_days: Cooling pause in days.

    Returns:
        Queries whose journal row changed.

    Raises:
        SupplierError: The journal cannot be read or written.
    """
    moment = _to_datetime(now)
    with _journal(db_path) as connection:
        return tuple(
            _apply_policy(
                connection,
                language,
                moment,
                cooldown_days=cooldown_days,
            )
        )


def analyse_next_cycle(
    db_path: Path,
    now: datetime | str,
    *,
    cooldown_days: int,
) -> CycleFunnel | None:
    """Claim one closed cycle, read its funnel and apply the query policy.

    The claim, both reads and the policy write run in one transaction: the
    ``analysed_at`` stamp is written together with the data it describes, so
    a second tick can never analyse the same cycle again.

    Args:
        db_path: Path to the operational database.
        now: Current UTC moment as a datetime or an ISO string.
        cooldown_days: Cooling pause in days.

    Returns:
        The funnel of the analysed cycle, or ``None`` without one.

    Raises:
        SupplierError: The journal cannot be read or written.
    """
    moment = _to_datetime(now)
    moment_text = _time_text(moment)
    with _journal(db_path) as connection:
        row = connection.execute(
            """
            UPDATE supplier_cycles
            SET status = ?, analysed_at = ?, updated_at = ?
            WHERE id = (
                SELECT id
                FROM supplier_cycles
                WHERE status = ? AND analysed_at IS NULL
                ORDER BY COALESCE(closed_at, opened_at) ASC, id ASC
                LIMIT 1
            ) AND analysed_at IS NULL
            RETURNING id, language
            """,
            (_CYCLE_ANALYSED, moment_text, moment_text, _CYCLE_CLOSED),
        ).fetchone()
        if row is None:
            return None
        funnel = _cycle_funnel(connection, int(row["id"]))
        if row["language"] is not None:
            _apply_policy(
                connection,
                str(row["language"]),
                moment,
                cooldown_days=cooldown_days,
            )
        return funnel


def _cycle_runs(connection: Connection, language: str) -> dict[str, list[QueryRun]]:
    """Read finished cycle runs grouped by query.

    Network errors and extraction drift say nothing about the topic: the
    page did not answer, so they are excluded from the query performance
    instead of lowering its reward as an ordinary empty run.
    """
    rows = connection.execute(
        """
        SELECT r.cycle_id, r.query, r.finished_at, r.links, r.dups, r.stored,
               r.browser_seconds, r.stop_reason,
               (SELECT COUNT(*)
                FROM videos AS v
                WHERE v.cycle_id = r.cycle_id
                  AND v.query = r.query
                  AND v.status = ?) AS downloaded
        FROM supplier_cycle_queries AS r
        WHERE r.language = ?
          AND r.finished_at IS NOT NULL
          AND COALESCE(r.stop_reason, '') NOT IN ('error', 'extraction_drift')
        ORDER BY r.finished_at ASC, r.cycle_id ASC
        """,
        (STATUS_DOWNLOADED, language),
    ).fetchall()
    runs: dict[str, list[QueryRun]] = {}
    for row in rows:
        finished_at = _to_datetime(str(row["finished_at"]))
        runs.setdefault(str(row["query"]), []).append(
            QueryRun(
                finished_at=finished_at,
                links=int(row["links"] or 0),
                dups=int(row["dups"] or 0),
                stored=int(row["stored"] or 0),
                browser_seconds=float(row["browser_seconds"] or 0.0),
                downloaded=int(row["downloaded"] or 0),
                stop_reason=None if row["stop_reason"] is None else str(row["stop_reason"]),
            )
        )
    return runs


def _video_funnels(connection: Connection, language: str) -> dict[str, _Funnel]:
    """Read the video funnel of one language grouped by query."""
    rows = connection.execute(
        """
        SELECT query,
               COUNT(*) AS found,
               SUM(CASE WHEN status IN ('approved', 'downloaded') THEN 1 ELSE 0 END)
                   AS approved,
               SUM(CASE WHEN status = 'downloaded' THEN 1 ELSE 0 END) AS downloaded
        FROM videos
        WHERE language = ?
          AND cycle_id IS NOT NULL
        GROUP BY query
        """,
        (language,),
    ).fetchall()
    return {
        str(row["query"]): _Funnel(
            found=int(row["found"]),
            approved=int(row["approved"] or 0),
            downloaded=int(row["downloaded"] or 0),
        )
        for row in rows
    }


def _rejection_funnels(
    connection: Connection,
    language: str,
) -> dict[str, tuple[tuple[str, int], ...]]:
    """Read rejected card counts of one language grouped by query and reason."""
    rows = connection.execute(
        """
        SELECT query, reject_reason, COUNT(*) AS total
        FROM videos
        WHERE language = ?
          AND cycle_id IS NOT NULL
          AND status = 'rejected'
          AND reject_reason IS NOT NULL
          AND reject_reason <> ''
        GROUP BY query, reject_reason
        ORDER BY query ASC, total DESC, reject_reason ASC
        """,
        (language,),
    ).fetchall()
    reasons: dict[str, list[tuple[str, int]]] = {}
    for row in rows:
        reasons.setdefault(str(row["query"]), []).append(
            (str(row["reject_reason"]), int(row["total"]))
        )
    return {query: tuple(items) for query, items in reasons.items()}


def _apply_policy(
    connection: Connection,
    language: str,
    now: datetime,
    *,
    cooldown_days: int,
) -> list[str]:
    """Apply the fresh-yield policy inside an open transaction."""
    rows = connection.execute(
        """
        SELECT query, status, attempts, last_used_at, cooldown_until
        FROM supplier_queries
        WHERE language = ?
        """,
        (language,),
    ).fetchall()
    if not rows:
        return []
    runs = _cycle_runs(connection, language)
    funnels = _video_funnels(connection, language)
    stats = [
        _performance(
            language,
            row,
            runs.get(str(row["query"]), []),
            funnels.get(str(row["query"]), _Funnel()),
            (),
        )
        for row in rows
    ]
    survivors = set(_survivor_queries(stats, _policy_keep(connection, language)))
    updates = _policy_updates(rows, runs, language, now, cooldown_days, survivors)
    if updates:
        connection.executemany(
            """
            UPDATE supplier_queries
            SET status = ?, cooldown_until = ?, attempts = ?, last_used_at = ?,
                updated_at = ?
            WHERE language = ? AND query = ?
            """,
            updates,
        )
    return [update[6] for update in updates]


def _policy_keep(connection: Connection, language: str) -> int:
    """Return the survivor limit from the two newest production cycles.

    Two cycles in a row without a downloaded video mean the current themes do
    not work: only the two best queries stay, the model fills the other eight
    slots. Otherwise the experiment keeps its regular six. Only cycles of the
    same language count, because every language has its own journal.

    A cycle whose every executed query stopped by ``extraction_drift`` is not
    an empty production cycle: it is skipped before the two newest cycles are
    taken, so it neither lowers the limit nor displaces a real empty cycle.
    """
    rows = connection.execute(
        """
        SELECT id, downloaded
        FROM (
            SELECT c.id,
                   COALESCE(c.closed_at, c.opened_at) AS finished_order,
                   (SELECT COUNT(*) FROM videos AS v
                    WHERE v.cycle_id = c.id AND v.status = ?) AS downloaded,
                   (SELECT COUNT(*) FROM supplier_cycle_queries AS q
                    WHERE q.cycle_id = c.id
                      AND q.finished_at IS NOT NULL) AS executed,
                   (SELECT COUNT(*) FROM supplier_cycle_queries AS q
                    WHERE q.cycle_id = c.id
                      AND q.stop_reason = 'extraction_drift') AS drifts
            FROM supplier_cycles AS c
            WHERE c.language = ?
              AND c.status IN ('closed', 'analysed')
              AND EXISTS (
                  SELECT 1 FROM supplier_cycle_queries AS q
                  WHERE q.cycle_id = c.id AND q.finished_at IS NOT NULL
              )
        ) AS cycles
        WHERE NOT (drifts > 0 AND drifts >= executed)
        ORDER BY finished_order DESC, id DESC
        LIMIT 2
        """,
        (STATUS_DOWNLOADED, language),
    ).fetchall()
    if len(rows) < 2:
        return CYCLE_KEEP
    if all(int(row["downloaded"] or 0) == 0 for row in rows):
        return ZERO_CYCLE_KEEP
    return CYCLE_KEEP


__all__ = [
    "analyse_next_cycle",
    "apply_query_policy",
    "cycle_stats",
    "next_cycle_queries",
    "pick_queries",
    "query_stats",
    "rank_queries",
    "recent_queries",
    "record_attempts",
    "record_cycle_query",
    "refresh_states",
    "select_survivors",
    "sync_seed_queries",
]
