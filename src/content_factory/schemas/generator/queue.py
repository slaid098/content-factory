"""Shared types of one local generator queue tick."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from content_factory.schemas.steps.settings import StepName


class QueueItem(Protocol):
    """Fields of a journal row used by the queue and the local steps."""

    @property
    def run_id(self) -> str: ...

    @property
    def profile(self) -> str: ...

    @property
    def file(self) -> str: ...

    @property
    def producer(self) -> str:
        """Producer that made the source of the row."""
        ...

    @property
    def type(self) -> str: ...

    @property
    def status(self) -> str: ...

    @property
    def frames(self) -> int | None: ...

    @property
    def source_path(self) -> str | None: ...

    @property
    def run_kind(self) -> str | None:
        """Kind of the run that owns the row; ``None`` for an orphan."""
        ...


@dataclass(frozen=True, slots=True)
class TickReport:
    """Outcome of one queue tick across every profile."""

    step: StepName
    released: int = 0
    claimed: int = 0
    advanced: int = 0
    failed: int = 0
    skipped: int = 0
    tripped: tuple[str, ...] = ()

    def code(self) -> str:
        """Return a short flow result code."""
        if self.tripped:
            return f"trip:{self.tripped[0]}"
        if self.claimed == 0:
            return "disabled" if self.skipped and not self.released else "idle"
        if self.failed and not self.advanced:
            return f"failed:{self.failed}"
        if self.failed:
            return f"partial:{self.advanced}/{self.failed}"
        return f"done:{self.advanced}"


__all__ = ["QueueItem", "TickReport"]
