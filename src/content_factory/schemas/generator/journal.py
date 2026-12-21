"""Journal ports of a generator run and of one rented server."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from content_factory.schemas.generator.prompt import ScenePrompt
from content_factory.schemas.generator.server import ServerConnection

RUN_KIND_GENERATION = "generation"
"""Journal rows owned by ``generate_batch`` and its recovery."""
RUN_KIND_UNIQ = "uniq"
WORKER_RUN_ID = "generate-worker"
"""Journal ``run_id`` marker of rentals created by the generic generate worker."""
"""Journal rows owned by the independent ``uniq_batch`` step."""

GENERATION_PRODUCERS = ("vast", "script", "card")
"""Producers of the generation lane, including its programmatic recipes."""
UNIQ_PRODUCERS = ("uniq",)
"""Producers of the independent uniq lane."""
LANE_PRODUCERS = {
    RUN_KIND_GENERATION: GENERATION_PRODUCERS,
    RUN_KIND_UNIQ: UNIQ_PRODUCERS,
}
"""Producer set of every run kind; consumers never cross it."""


@dataclass(frozen=True, slots=True)
class JournalPlanItem:
    """One planned item written to the run journal before the first call."""

    profile: str
    file: str
    producer: str
    type: str
    look_id: str | None = None
    seed: int | None = None
    frames: int | None = None


class RunJournal(Protocol):
    """Write the progress of one generator run and of its items.

    The concrete writer lives in ``db/run_journal.py``; the pipeline, the
    producers and the legacy batch service depend only on this port, so the
    generator capsule core stays database-free.
    """

    def start_run(
        self,
        *,
        run_id: str,
        profiles: Sequence[str],
        count: int,
        content_type: str | None,
        run_kind: str = RUN_KIND_GENERATION,
    ) -> None:
        """Insert the running row of the given kind before the first call."""
        ...

    def plan(self, run_id: str, items: Sequence[JournalPlanItem]) -> None:
        """Insert the planned items before any workflow is submitted."""
        ...

    def submitted(
        self,
        run_id: str,
        profile: str,
        file: str,
        prompt_id: str,
        attempt: int,
        contract_id: str | None,
        *,
        scene: ScenePrompt | None = None,
        look_id: str | None = None,
    ) -> None:
        """Record the prompt id and attempt immediately after the submit."""
        ...

    def downloaded(
        self,
        run_id: str,
        profile: str,
        file: str,
        source: str,
        frames: int | None = None,
        *,
        text_ready: bool = False,
    ) -> None:
        """Record the source path and, when measured, its frame count.

        ``text_ready`` moves a pipeline without a ``text`` block straight to
        the assembly queue instead of leaving it downloaded forever.
        """
        ...

    def qc_pending(
        self,
        run_id: str,
        profile: str,
        file: str,
        source: str,
        frames: int | None = None,
        *,
        seed: int | None = None,
        attempt: int | None = None,
    ) -> None:
        """Journal a rendered uniq source that waits for its QC check.

        A normal downloaded hook would let the text queue take the copy before
        the independent QC step has passed it, so the uniq producer uses this
        explicit state instead.
        """
        ...

    def postprocessing(
        self,
        run_id: str,
        profile: str,
        file: str,
        final: str,
    ) -> None:
        """Record the final path after the local post-processing."""
        ...

    def published(self, run_id: str, profile: str, file: str) -> None:
        """Mark the item done after its publication."""
        ...

    def failed(self, run_id: str, profile: str, file: str, error: str) -> None:
        """Mark the item failed with its reason."""
        ...

    def retry(self, run_id: str, profile: str, file: str, error: str) -> None:
        """Keep the item non-terminal for the next attempt."""
        ...

    def finish_run(self, run_id: str, status: str, error: str | None = None) -> None:
        """Close the run with its final status and reason."""
        ...

    def requeue(self, run_id: str, profile: str, file: str) -> None:
        """Drop a lost source path and put the item back into the queue."""
        ...


class ServerJournal(Protocol):
    """Write the rental lifecycle of one generator process.

    The concrete writer lives in ``db/server_journal.py``; the rental session
    depends only on this port, so the capsule core stays database-free.
    """

    def start(
        self,
        *,
        run_id: str | None,
        profile: str | None,
        gpu: str | None,
        image: str | None,
        cost_per_hour: float | None,
    ) -> str:
        """Insert the ``renting`` row and return its journal identifier."""
        ...

    def bind(self, server_id: str, contract_id: str) -> None:
        """Bind the Vast.ai contract id returned by ``create_instance``."""
        ...

    def ready(
        self,
        server_id: str,
        connection: ServerConnection,
        cost_per_hour: float | None,
    ) -> None:
        """Store the address of the ready ComfyUI server."""
        ...

    def destroying(self, server_id: str, error: str | None = None) -> None:
        """Mark the rental as being destroyed now."""
        ...

    def destroyed(self, server_id: str) -> None:
        """Mark the rental destroyed after a verified teardown."""
        ...

    def lost(self, server_id: str, error: str | None = None) -> None:
        """Mark the terminal ``lost`` state of a vanished instance."""
        ...


__all__ = [
    "GENERATION_PRODUCERS",
    "LANE_PRODUCERS",
    "RUN_KIND_GENERATION",
    "RUN_KIND_UNIQ",
    "UNIQ_PRODUCERS",
    "JournalPlanItem",
    "RunJournal",
    "ServerJournal",
]
