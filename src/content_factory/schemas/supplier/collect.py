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
    EXTRACTION_DRIFT = "extraction_drift"


@dataclass(frozen=True, slots=True)
class ExtractionDrift:
    """Evidence of visible search cards that the query failed to extract.

    ``probe`` is the JSON-ready payload of the fixed read-only page probe:
    URL, title, visible anchors and the card markers. It is kept as a
    first-class incident field so the page can be diagnosed after the DOM
    changes again.
    """

    url: str
    title: str
    probe: dict[str, object]
    visible_cards: int
    extracted_cards: int = 0


@dataclass(frozen=True, slots=True)
class QueryOutcome:
    """Counters of one query run inside a collector window.

    ``error`` keeps the original failure of an ERROR stop so the flow can
    classify it as a network retry, an unavailable search or a real MCP
    failure instead of treating every error as an unavailable browser.
    ``evidence`` carries the page probe of an EXTRACTION_DRIFT stop, and
    ``incident_id`` names the stored incident of that same drift.
    """

    stop_reason: QueryStopReason = QueryStopReason.DONE
    links: int = 0
    dups: int = 0
    stored: int = 0
    error: SupplierError | None = None
    evidence: ExtractionDrift | None = None
    incident_id: str | None = None


class CollectOutcome(StrEnum):
    """Outcome of one collector tick."""

    DONE = "done"
    ENOUGH_STOCK = "enough_stock"
    NO_QUERIES = "no_queries"
    PROFILE_BUSY = "profile_busy"
    MCP_UNAVAILABLE = "mcp_unavailable"
    CAPTCHA = "captcha"
    DEADLINE = "deadline"
    EXTRACTION_DRIFT = "extraction_drift"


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
    "ExtractionDrift",
    "QueryOutcome",
    "QueryStopReason",
]
