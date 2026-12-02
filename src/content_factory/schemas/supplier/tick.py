"""Outcome of one supplier tick written to the run journal."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from content_factory.schemas.supplier.results import BatchReport


@dataclass(frozen=True, slots=True)
class TickResult:
    """Outcome of one journaled tick.

    ``status`` is the journal status of the tick and ``error`` is the failure
    text of a crashed one, so a tick that raised is reported as failed and a
    tick without work keeps the code of its empty report.
    """

    report: BatchReport
    status: str
    error: str | None = None
    paused: bool = False

    def code(self) -> str:
        """Return the flow result code of the tick."""
        if self.paused:
            return "paused"
        return "failed" if self.error is not None else self.report.code()


class QueriesOutcome(StrEnum):
    """Outcome of one query planning tick."""

    ENOUGH_STOCK = "enough_stock"
    PAUSED = "paused"
    CYCLE_OPEN = "cycle_open"
    STARTED = "started"
    OPENED = "opened"
    ZERO_PAUSE = "zero_pause"
    NO_QUERIES = "no_queries"


@dataclass(frozen=True, slots=True)
class QueriesTickResult:
    """What one query planning tick did with the next cycle."""

    outcome: QueriesOutcome
    language: str | None = None
    queries: int = 0
    cycle_id: int | None = None
    analysis: str = ""

    def code(self) -> str:
        """Return the flow result code of the tick."""
        return self.outcome.value


__all__ = ["QueriesOutcome", "QueriesTickResult", "TickResult"]
