"""Outcome of one supplier tick written to the run journal."""

from __future__ import annotations

from dataclasses import dataclass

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

    def code(self) -> str:
        """Return the flow result code of the tick."""
        return "failed" if self.error is not None else self.report.code()


__all__ = ["TickResult"]
