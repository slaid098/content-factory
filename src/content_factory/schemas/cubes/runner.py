"""Public DTOs of the production item queue runner."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class EnqueueItem:
    """One item to put into the queue for every selected variant."""

    item_key: str
    inputs: Mapping[str, Any] = field(default_factory=dict)
    state: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class EnqueueReport:
    """Counters of one enqueue call."""

    created: int = 0
    skipped: int = 0


@dataclass(frozen=True, slots=True)
class StepPassReport:
    """Counters and stable outcome code of one cube step pass."""

    claimed: int = 0
    ok: int = 0
    rejected: int = 0
    retry: int = 0
    failed: int = 0
    released: int = 0

    @property
    def progressed(self) -> bool:
        """Return whether at least one item advanced or reached a verdict."""
        return self.ok > 0 or self.rejected > 0

    @property
    def code(self) -> str:
        """Return the stable pass code for mapping to a tick outcome.

        ``idle`` means nothing was claimed, ``done`` means every claimed item
        finished as ok, ``partial`` means some item moved while some failed,
        retried or was rejected, ``failed`` means permanent failures without
        any movement and ``retry`` means only temporary retries.
        """
        if self.claimed == 0:
            return "idle"
        if self.progressed:
            if (
                self.ok == self.claimed
                and self.failed == 0
                and self.retry == 0
                and self.rejected == 0
            ):
                return "done"
            return "partial"
        if self.failed > 0:
            return "failed"
        return "retry"


__all__ = ["EnqueueItem", "EnqueueReport", "StepPassReport"]
