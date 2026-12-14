"""Outcome of one uniq batch and the guard verdict it implies."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from content_factory.schemas.generator.run import RunStatus
from content_factory.schemas.steps.settings import TickOutcome


class BatchKind(StrEnum):
    """Why one uniq batch returned its code."""

    RUN = "run"
    BUSY = "busy"
    NO_SOURCES = "no_sources"
    PAUSED = "paused"


@dataclass(frozen=True, slots=True)
class UniqBatchOutcome:
    """Outcome code of one batch and the guard verdict it implies.

    ``tick`` is the outcome of a scheduled tick for the chosen profile. A
    batch that paused the step has already written its reason through
    ``pause_step`` and returns ``None``, so the flow does not record the same
    stop twice.
    """

    kind: BatchKind
    code: str
    status: str | None = None
    generated: int = 0
    failed: int = 0

    @property
    def tick(self) -> TickOutcome | None:
        """Return the guard outcome of the scheduled tick or ``None``."""
        if self.kind is BatchKind.PAUSED:
            return None
        if self.kind is BatchKind.BUSY:
            return TickOutcome.NEUTRAL
        if self.kind is BatchKind.NO_SOURCES:
            return TickOutcome.IDLE
        if self.generated and not self.failed:
            return TickOutcome.SUCCESS
        if self.generated:
            return TickOutcome.PROGRESS
        if self.failed:
            return TickOutcome.FAILED
        if self.status == RunStatus.RETRY.value:
            return TickOutcome.IDLE
        return TickOutcome.NEUTRAL


__all__ = ["BatchKind", "UniqBatchOutcome"]
