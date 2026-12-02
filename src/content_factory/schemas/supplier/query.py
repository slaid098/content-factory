"""Search query journal statistics of one language."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class QueryStat:
    """One journal query with its funnel counters and score.

    ``score`` is ``(downloaded + 1) / (attempts + 2)``: a query that produces
    downloaded videos ranks above one that has only attempts.
    """

    language: str
    query: str
    status: str
    attempts: int
    found: int
    approved: int
    downloaded: int
    score: float
    cooldown_until: str | None


@dataclass(frozen=True, slots=True)
class QueryPerformance:
    """Cycle-era performance of one journal query.

    ``reward`` is the downloaded count over the minutes the browser spent on
    the query, so a fast query with one download beats a slow query with one
    download. Attempts and browser time come from cycle runs, videos from the
    cards those cycles stored; a run interrupted by a network failure is not
    counted, because the topic is not at fault.
    """

    language: str
    query: str
    status: str
    attempts: int
    links: int
    dups: int
    stored: int
    found: int
    approved: int
    downloaded: int
    rejections: tuple[tuple[str, int], ...]
    browser_seconds: float
    reward: float
    cooldown_until: str | None

    @property
    def fresh(self) -> bool:
        """Return whether the query has never been tried."""
        return self.attempts == 0


@dataclass(frozen=True, slots=True)
class QueryBatch:
    """Queries returned by the cycle generator and its short analysis."""

    queries: tuple[str, ...] = ()
    analysis: str = ""


__all__ = ["QueryBatch", "QueryPerformance", "QueryStat"]
