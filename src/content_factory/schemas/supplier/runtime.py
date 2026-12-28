"""Runtime rows of the supplier flows: cycles, runs, pauses and leases.

The database modules build these types from the stored rows; flows and
services pass them around without touching the driver layer. Every timestamp
is an aware UTC datetime, and every status string matches the ``CHECK`` of its
table.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class SupplierCycle:
    """One analysis cycle of a supplier language.

    ``status`` is ``open``, ``closed`` or ``analysed``; ``analysed_at`` is
    written when the cycle statistics are computed.
    """

    id: int
    language: str | None
    opened_at: datetime | None
    closed_at: datetime | None
    analysed_at: datetime | None
    status: str | None
    updated_at: datetime | None


@dataclass(frozen=True, slots=True)
class CycleFunnel:
    """Counters of one supplier cycle, from its queries and its videos.

    ``queries`` is how many queries the cycle planned, ``executed`` how many
    of them the collector already ran; ``drifts`` counts executed queries
    stopped by ``extraction_drift``, while ``found`` counts every card the
    cycle stored; ``approved`` and ``downloaded`` follow the video statuses.
    """

    cycle_id: int
    language: str | None
    status: str | None
    opened_at: datetime | None
    closed_at: datetime | None
    queries: int
    executed: int
    drifts: int
    links: int
    dups: int
    stored: int
    found: int
    approved: int
    downloaded: int
    browser_seconds: float


@dataclass(frozen=True, slots=True)
class CycleQuery:
    """One search query of a cycle with its funnel counters."""

    cycle_id: int
    language: str
    query: str
    position: int | None
    started_at: datetime | None
    finished_at: datetime | None
    links: int
    dups: int
    stored: int
    browser_seconds: float
    stop_reason: str | None

    @property
    def query_id(self) -> str:
        """Return the stable journal key of this planned query."""
        return f"{self.cycle_id}:{self.language}:{self.query}"


@dataclass(frozen=True, slots=True)
class FlowRun:
    """One tick of a flow as recorded in the run journal.

    ``finished_at`` is ``None`` while the tick runs; ``status`` is ``running``,
    ``done``, ``failed`` or ``empty``, where ``empty`` means the tick had no
    work and is not an error.
    """

    id: int
    flow: str
    started_at: datetime
    finished_at: datetime | None
    taken: int
    produced: int
    skipped: int
    status: str
    error: str | None


@dataclass(frozen=True, slots=True)
class FlowState:
    """Pause and progress of one flow.

    ``paused_until`` is the earliest moment the flow may run again; while a
    pause is set, ``pause_reason`` explains it and ``empty_streak`` counts the
    ticks without progress.
    """

    flow: str
    paused_until: datetime | None
    pause_reason: str | None
    last_success_at: datetime | None
    empty_streak: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ClaimedVideo:
    """One queued video leased by a flow step.

    The lease does not change the video status: it only keeps the row away
    from other claimants until ``lease_until``.
    """

    video_id: str
    lease_owner: str
    lease_until: datetime
