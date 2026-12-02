"""State machine and funnel counters behind the supplier query journal.

The journal stores attempts and the last cooldown, while the funnel is counted
from ``videos`` by language and query. This module keeps that pure logic away
from the journal's SQL and connection handling; every function is private to
the supplier capsule.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from content_factory.schemas.database.port import Connection, Row
from content_factory.schemas.supplier.query import QueryPerformance, QueryStat

_ACTIVE = "active"
_COOLING = "cooling"
_RETIRED = "retired"
_FRESH_SHARE = 0.05


@dataclass(frozen=True, slots=True)
class _Funnel:
    """Counters of one query read from the videos table."""

    found: int = 0
    approved: int = 0
    downloaded: int = 0


@dataclass(frozen=True, slots=True)
class _Run:
    """One finished cycle run of a query."""

    finished_at: datetime
    links: int
    dups: int
    stored: int
    browser_seconds: float
    downloaded: int


def _funnel(connection: Connection, language: str) -> dict[str, _Funnel]:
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


def _state_updates(
    rows: Sequence[Row],
    language: str,
    funnel: dict[str, _Funnel],
    now: datetime,
    cooldown_days: int,
    retire_after: int,
) -> list[tuple[str, str | None, str, str, str]]:
    """Build status updates for the rows whose state changed."""
    updates: list[tuple[str, str | None, str, str, str]] = []
    for row in rows:
        update = _state_update(row, language, funnel, now, cooldown_days, retire_after)
        if update is not None:
            updates.append(update)
    return updates


def _state_update(
    row: Row,
    language: str,
    funnel: dict[str, _Funnel],
    now: datetime,
    cooldown_days: int,
    retire_after: int,
) -> tuple[str, str | None, str, str, str] | None:
    """Build one status update tuple when the row state changed."""
    query = str(row["query"])
    item = funnel.get(query, _Funnel())
    status, cooldown = _next_state(
        attempts=int(row["attempts"]),
        downloaded=item.downloaded,
        cooldown_until=_parse_time(row["cooldown_until"]),
        now=now,
        cooldown_days=cooldown_days,
        retire_after=retire_after,
    )
    cooldown_text = cooldown.astimezone(UTC).isoformat() if cooldown is not None else None
    if status == str(row["status"]) and cooldown_text == _optional_text(row["cooldown_until"]):
        return None
    return (status, cooldown_text, now.astimezone(UTC).isoformat(), language, query)


def _next_state(
    *,
    attempts: int,
    downloaded: int,
    cooldown_until: datetime | None,
    now: datetime,
    cooldown_days: int,
    retire_after: int,
) -> tuple[str, datetime | None]:
    """Return the status and cooldown of one query after the funnel.

    An expired cooldown becomes active again and keeps its past timestamp: the
    query then has one last attempt before ``retire_after`` retires it, and a
    refresh with no attempt between does not start a new cooldown.
    """
    if downloaded > 0:
        return _ACTIVE, None
    if attempts >= retire_after:
        return _RETIRED, None
    if attempts >= 2:
        if cooldown_until is None:
            return _COOLING, now + timedelta(days=cooldown_days)
        if cooldown_until <= now:
            return _ACTIVE, cooldown_until
        return _COOLING, cooldown_until
    return _ACTIVE, None


def _statistics(
    language: str,
    rows: Sequence[Row],
    funnel: dict[str, _Funnel],
) -> list[QueryStat]:
    """Build and rank the public statistics of every journal row."""
    stats = [_stat(language, row, funnel) for row in rows]
    stats.sort(key=lambda item: (-item.score, item.query))
    return stats


def _stat(language: str, row: Row, funnel: dict[str, _Funnel]) -> QueryStat:
    """Build one public statistic from a journal row."""
    query = str(row["query"])
    attempts = int(row["attempts"])
    item = funnel.get(query, _Funnel())
    return QueryStat(
        language=language,
        query=query,
        status=str(row["status"]),
        attempts=attempts,
        found=item.found,
        approved=item.approved,
        downloaded=item.downloaded,
        score=(item.downloaded + 1) / (attempts + 2),
        cooldown_until=_optional_text(row["cooldown_until"]),
    )


def _clean_queries(queries: Sequence[str]) -> list[str]:
    """Normalize spaces and drop blank or repeated queries."""
    seen: set[str] = set()
    result: list[str] = []
    for item in queries:
        value = " ".join(item.split())
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def _time_text(value: datetime | str) -> str:
    """Serialize a moment to one UTC ISO form used by every comparison."""
    return _to_datetime(value).astimezone(UTC).isoformat()


def _to_datetime(value: datetime | str) -> datetime:
    """Parse a stored moment and make it timezone-aware UTC."""
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _parse_time(value: object) -> datetime | None:
    """Parse an optional stored timestamp."""
    if value is None:
        return None
    return _to_datetime(str(value))


def _optional_text(value: object) -> str | None:
    """Return a stored nullable text value."""
    return None if value is None else str(value)


def _reward(downloaded: int, browser_seconds: float) -> float:
    """Return downloads per browser minute, never counting less than a minute."""
    return downloaded / max(max(float(browser_seconds), 0.0) / 60.0, 1.0)


def _performance(
    language: str,
    row: Row,
    runs: Sequence[_Run],
    funnel: _Funnel,
    rejections: Sequence[tuple[str, int]],
) -> QueryPerformance:
    """Build the cycle-era performance of one journal row."""
    cycle_attempts = len(runs)
    journal_attempts = int(row["attempts"])
    browser_seconds = sum(item.browser_seconds for item in runs)
    return QueryPerformance(
        language=language,
        query=str(row["query"]),
        status=str(row["status"]),
        attempts=cycle_attempts if cycle_attempts else journal_attempts,
        links=sum(item.links for item in runs),
        dups=sum(item.dups for item in runs),
        stored=sum(item.stored for item in runs),
        found=funnel.found,
        approved=funnel.approved,
        downloaded=funnel.downloaded,
        rejections=tuple(rejections),
        browser_seconds=browser_seconds,
        reward=_reward(funnel.downloaded, browser_seconds),
        cooldown_until=_optional_text(row["cooldown_until"]),
    )


def _rank(stats: Sequence[QueryPerformance], limit: int) -> list[str]:
    """Rank active queries by reward and reserve a slot for a fresh one.

    A fresh query has no attempts and therefore no reward; without the
    research slot it would never reach a batch. When at least one slot is
    available, the best fresh query takes it even if a tried query had a
    higher reward.
    """
    if limit <= 0:
        return []
    eligible = [item for item in stats if item.status == _ACTIVE]
    ordered = sorted(eligible, key=lambda item: (-item.reward, -item.stored, item.query))
    chosen = ordered[:limit]
    fresh = next((item for item in ordered if item.fresh), None)
    if fresh is not None and all(item.query != fresh.query for item in chosen):
        chosen = [*chosen[: limit - 1], fresh]
    return [
        item.query
        for item in sorted(chosen, key=lambda item: (-item.reward, -item.stored, item.query))
    ]


def _policy_updates(
    rows: Sequence[Row],
    runs: dict[str, list[_Run]],
    language: str,
    now: datetime,
    cooldown_days: int,
    retire_after: int,
) -> list[tuple[str, str | None, int, str | None, str, str, str]]:
    """Build the journal updates of the fresh-yield query policy."""
    updates: list[tuple[str, str | None, int, str | None, str, str, str]] = []
    for row in rows:
        update = _policy_update(
            row,
            runs.get(str(row["query"]), []),
            language,
            now,
            cooldown_days,
            retire_after,
        )
        if update is not None:
            updates.append(update)
    return updates


def _policy_update(
    row: Row,
    runs: list[_Run],
    language: str,
    now: datetime,
    cooldown_days: int,
    retire_after: int,
) -> tuple[str, str | None, int, str | None, str, str, str] | None:
    """Return the new journal state of one query, or ``None`` without changes."""
    status = str(row["status"])
    cooldown = _parse_time(row["cooldown_until"])
    attempts = int(row["attempts"])
    last_used = _parse_time(row["last_used_at"])
    newest = runs[-1].finished_at if runs else None
    if newest is not None and (last_used is None or newest > last_used):
        attempts = len(runs)
        last_used = newest
        if _trailing_empty(runs) >= retire_after:
            status, cooldown = _RETIRED, None
        elif attempts >= 2 and _fresh_ratio(runs[-1]) < _FRESH_SHARE:
            status, cooldown = _COOLING, now + timedelta(days=cooldown_days)
        else:
            status, cooldown = _ACTIVE, None
    elif status == _COOLING and cooldown is not None and cooldown <= now:
        status, cooldown = _ACTIVE, None
    else:
        return None
    return (
        status,
        cooldown.astimezone(UTC).isoformat() if cooldown is not None else None,
        attempts,
        last_used.astimezone(UTC).isoformat() if last_used is not None else None,
        now.astimezone(UTC).isoformat(),
        language,
        str(row["query"]),
    )


def _trailing_empty(runs: Sequence[_Run]) -> int:
    """Count the newest attempts that produced no downloaded video."""
    empty = 0
    for run in reversed(runs):
        if run.downloaded > 0:
            break
        empty += 1
    return empty


def _fresh_ratio(run: _Run) -> float:
    """Return the share of new links in the newest attempt."""
    return run.stored / run.links if run.links > 0 else 0.0
