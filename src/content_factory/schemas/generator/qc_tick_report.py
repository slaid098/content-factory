"""Counters of one independent QC tick of a uniq profile."""

from __future__ import annotations

from dataclasses import dataclass

from content_factory.schemas.steps.settings import TickOutcome


@dataclass(frozen=True, slots=True)
class QcTickReport:
    """Counters of one QC tick of one profile."""

    profile_id: str
    due: int = 0
    passed: int = 0
    retried: int = 0
    failed: int = 0

    @property
    def processed(self) -> int:
        """Return how many due checks this tick finished."""
        return self.passed + self.retried + self.failed

    def outcome(self) -> TickOutcome:
        """Return the guard outcome of the tick.

        A quality failure is work done by the check, not a failure of the QC
        step: only an unclaimed non-empty queue is idle. Infrastructure errors
        surface as an exception of the flow and are recorded as failed there.
        """
        if self.due == 0:
            return TickOutcome.SKIPPED
        if self.processed == 0:
            return TickOutcome.IDLE
        return TickOutcome.PROGRESS

    def code(self) -> str:
        """Return a short flow result code."""
        if self.due == 0:
            return "qc_idle"
        if self.processed == 0:
            return "qc_busy"
        return f"qc:passed={self.passed} retried={self.retried} failed={self.failed}"
