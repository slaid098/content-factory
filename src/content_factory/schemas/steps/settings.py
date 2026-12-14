"""Step settings, state and tick outcomes of production steps.

A step is one scheduled production loop, such as ``generation``. Every
profile owns a pair ``(profile_id, step)`` with its mode, goals and guard
limits. The guard reads the counters of the state and decides when a step
must stop; the schemas here are the shared vocabulary of the database, the
service and the API.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.profiles.registry import PipelineBlock

DEFAULT_LIMIT = 1
DEFAULT_QUEUE_LIMIT = 5
DEFAULT_MAX_ERRORS = 3
DEFAULT_MAX_IDLE_TICKS = 6


class StepName(StrEnum):
    """Production steps with their own settings and guard.

    A new step is added here together with its flow.
    """

    GENERATION = "generation"
    TEXT = "text"
    ASSEMBLY = "assembly"
    UNIQ = "uniq"
    UNIQ_QC = "uniq_qc"


_QUEUE_STEPS = frozenset({StepName.TEXT, StepName.ASSEMBLY})

_STEP_BLOCKS = {
    StepName.GENERATION: PipelineBlock.GENERATION,
    StepName.UNIQ: PipelineBlock.UNIQ,
    StepName.UNIQ_QC: PipelineBlock.QC,
    StepName.TEXT: PipelineBlock.TEXT,
    StepName.ASSEMBLY: PipelineBlock.ASSEMBLY,
}


def block_of(step: StepName) -> PipelineBlock:
    """Return the pipeline block a production step belongs to."""
    return _STEP_BLOCKS[step]


def is_applicable(step: StepName, pipeline: tuple[PipelineBlock, ...]) -> bool:
    """Return whether the profile pipeline declares the block of a step."""
    return block_of(step) in pipeline


class StepMode(StrEnum):
    """Whether the scheduler may start the step by itself."""

    MANUAL = "manual"
    AUTO = "auto"


class TickOutcome(StrEnum):
    """What one scheduled tick did for a profile and step."""

    SKIPPED = "skipped"
    SUCCESS = "success"
    PROGRESS = "progress"
    IDLE = "idle"
    FAILED = "failed"
    NEUTRAL = "neutral"


@dataclass(frozen=True, slots=True)
class StepSettings:
    """Stored or effective settings of one profile and step.

    ``target = 0`` disables the step for this profile while the mode stays as
    the user set it. ``refill_at`` is the low-stock threshold of a generation
    step; it is always below ``target`` when the target is positive and is
    stored for the compatibility of old rows. The uniq step is complete at
    ``stock >= target`` only, so its ``refill_at`` never takes part in the
    decision. A typed profile has exactly one goal pair, whichever content
    type it produces.
    """

    profile_id: str
    step: StepName
    mode: StepMode
    target: int
    refill_at: int
    limit: int
    max_errors: int
    max_idle_ticks: int


@dataclass(frozen=True, slots=True)
class PhotoGoal:
    """Legacy photo goal of a combined video+photo profile.

    A combined profile keeps its photo goal in ``photo_target`` and
    ``photo_refill_at`` of the same generation row as the video goal. The
    split moves these two values to the regular ``target`` and ``refill_at``
    of the new posts profile; the source columns are then cleared.
    """

    target: int
    refill_at: int


@dataclass(frozen=True, slots=True)
class StepState:
    """Counters of the guard of one profile and step."""

    error_streak: int
    idle_ticks: int
    last_tick_at: str | None
    last_success_at: str | None
    last_progress_at: str | None
    tripped_at: str | None
    trip_reason: str | None


@dataclass(frozen=True, slots=True)
class TripVerdict:
    """Result of the guard: a stop reason or ``None`` to keep going."""

    reason: str | None = None


EMPTY_STATE = StepState(0, 0, None, None, None, None, None)


def default_settings(
    profile_id: str,
    step: StepName,
    config: GeneratorConfig,
) -> StepSettings:
    """Return the settings of a profile without a stored row.

    Generation, uniq and uniq QC start paused. Text and assembly are local
    queue ticks: they start automatically and take a small batch. Generation
    follows the global generator goal and threshold. The uniq step starts with
    its own zero goal and threshold: a paid render never inherits the
    generation goal and must be enabled for a profile with an explicit
    positive target. The QC gate is local to a profile and has no goal of its
    own; its mode only decides whether a scheduled tick checks the queue. The
    guard limits are the project defaults.

    Args:
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Production step the settings belong to.
        config: Global generator goal and refill threshold.
    """
    queued = step in _QUEUE_STEPS
    gated = step in (StepName.UNIQ, StepName.UNIQ_QC)
    return StepSettings(
        profile_id=profile_id,
        step=step,
        mode=StepMode.AUTO if queued else StepMode.MANUAL,
        target=0 if gated else config.target,
        refill_at=0 if gated else config.refill_at,
        limit=DEFAULT_QUEUE_LIMIT if queued else DEFAULT_LIMIT,
        max_errors=DEFAULT_MAX_ERRORS,
        max_idle_ticks=DEFAULT_MAX_IDLE_TICKS,
    )


__all__ = [
    "DEFAULT_LIMIT",
    "DEFAULT_MAX_ERRORS",
    "DEFAULT_MAX_IDLE_TICKS",
    "DEFAULT_QUEUE_LIMIT",
    "EMPTY_STATE",
    "StepMode",
    "StepName",
    "StepSettings",
    "StepState",
    "TickOutcome",
    "TripVerdict",
    "block_of",
    "default_settings",
    "is_applicable",
]
