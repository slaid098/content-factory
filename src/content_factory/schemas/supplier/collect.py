"""Outcomes of the browser-only collector window and of its queries."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from content_factory.exceptions.errors import SupplierError


class QueryStopReason(StrEnum):
    """Why one search query of a collector window stopped."""

    DONE = "done"
    CAPTCHA = "captcha"
    DEADLINE = "deadline"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class QueryOutcome:
    """Counters of one query run inside a collector window.

    ``error`` keeps the original failure of an ERROR stop so the flow can
    classify it as a network retry, an unavailable search or a real MCP
    failure instead of treating every error as an unavailable browser.
    """

    stop_reason: QueryStopReason = QueryStopReason.DONE
    links: int = 0
    dups: int = 0
    stored: int = 0
    error: SupplierError | None = None


class CollectOutcome(StrEnum):
    """Outcome of one collector tick."""

    DONE = "done"
    ENOUGH_STOCK = "enough_stock"
    NO_QUERIES = "no_queries"
    PROFILE_BUSY = "profile_busy"
    MCP_UNAVAILABLE = "mcp_unavailable"
    CAPTCHA = "captcha"
    DEADLINE = "deadline"


@dataclass(frozen=True, slots=True)
class CollectResult:
    """Result of one collector window.

    ``skipped`` counts the planned queries the tick left for the next one,
    so the flow journal shows how much of the window survived. ``error`` is
    the original failure of an unavailable window; ``None`` means the step
    stopped without an exception (enough stock, no queries, a busy profile or
    a deadline). ``incident_id`` names the stored browser incident, when one
    was written before the session closed.
    """

    outcome: CollectOutcome
    queries_run: int = 0
    skipped: int = 0
    links: int = 0
    dups: int = 0
    stored: int = 0
    error: SupplierError | None = None
    incident_id: str | None = None


__all__ = [
    "CollectOutcome",
    "CollectResult",
    "QueryOutcome",
    "QueryStopReason",
]
