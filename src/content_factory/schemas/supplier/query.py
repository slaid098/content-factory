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


__all__ = ["QueryStat"]
