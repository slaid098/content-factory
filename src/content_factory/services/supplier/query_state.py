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
from content_factory.schemas.supplier.query import QueryStat

_ACTIVE = "active"
_COOLING = "cooling"
_RETIRED = "retired"


@dataclass(frozen=True, slots=True)
class _Funnel:
    """Counters of one query read from the videos table."""

    found: int = 0
    approved: int = 0
    downloaded: int = 0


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
