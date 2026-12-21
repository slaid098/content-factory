"""Step settings, state and tick outcomes of production steps.

A step is one scheduled production loop, such as ``generation`` or a recipe
step id such as ``render``. Every profile owns a pair ``(profile_id, step)``
with its mode, goals and guard limits. The guard reads the counters of the
state and decides when a step must stop; the schemas here are the shared
vocabulary of the database, the service and the API.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import WorkType
from content_factory.schemas.profiles.registry import PipelineBlock

DEFAULT_LIMIT = 1
DEFAULT_QUEUE_LIMIT = 5
DEFAULT_MAX_ERRORS = 3
DEFAULT_MAX_IDLE_TICKS = 6
MAX_STEP_ID_LENGTH = 64

STEP_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")


class StepName(StrEnum):
    """Legacy production steps with their own settings and guard.

    Recipe steps use their own stable ids declared in ``profile.yaml``.
    """

    GENERATION = "generation"
    TEXT = "text"
    ASSEMBLY = "assembly"
    UNIQ = "uniq"
    UNIQ_QC = "uniq_qc"


_QUEUE_STEPS = frozenset({StepName.TEXT, StepName.ASSEMBLY})
_LEGACY_VALUES = frozenset(step.value for step in StepName)

_STEP_BLOCKS = {
    StepName.GENERATION: PipelineBlock.GENERATION,
    StepName.UNIQ: PipelineBlock.UNIQ,
    StepName.UNIQ_QC: PipelineBlock.QC,
    StepName.TEXT: PipelineBlock.TEXT,
    StepName.ASSEMBLY: PipelineBlock.ASSEMBLY,
}


def step_value(step: str | StepName) -> str:
    """Return the stored string id of a legacy or recipe step."""
    if isinstance(step, StepName):
        return step.value
    return str(step)


def normalize_step(step: str | StepName) -> str | StepName:
    """Keep legacy names as :class:`StepName` and recipe ids as plain strings."""
    if isinstance(step, StepName):
        return step
    value = str(step)
    if value in _LEGACY_VALUES:
        return StepName(value)
    return value


def is_safe_step_id(step: object) -> bool:
    """Return whether *step* is a safe non-empty slug with a bounded length."""
    if not isinstance(step, str):
        return False
    value = step.value if isinstance(step, StepName) else step
    return len(value) <= MAX_STEP_ID_LENGTH and STEP_ID_RE.fullmatch(value) is not None


def require_step_id(step: object) -> str:
    """Validate a step id before it reaches SQL or a path.

    Args:
        step: Legacy step name or dynamic recipe step id.

    Returns:
        The string id to store in the ``step`` column.

    Raises:
        ValueError: The id is empty, unsafe or too long.
    """
    value = step.value if isinstance(step, StepName) else step
    if not isinstance(value, str) or len(value) > MAX_STEP_ID_LENGTH:
        raise ValueError(f"недопустимый id шага: {value!r}")
    if STEP_ID_RE.fullmatch(value) is None:
        raise ValueError(
            f"недопустимый id шага {value!r}: допустимы [a-z0-9][a-z0-9_-]*, "
            f"не длиннее {MAX_STEP_ID_LENGTH}"
        )
    return value


def block_of(step: StepName) -> PipelineBlock:
    """Return the pipeline block a legacy production step belongs to."""
    return _STEP_BLOCKS[step]


def is_applicable(step: StepName, pipeline: tuple[PipelineBlock, ...]) -> bool:
    """Return whether the profile pipeline declares the block of a legacy step."""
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
    type it produces. Recipe steps carry their own id and start with a zero
    goal; the legacy steps keep their string names and values.
    """

    profile_id: str
    step: str | StepName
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
    step: str | StepName,
    config: GeneratorConfig,
    work_type: WorkType | str | None = None,
) -> StepSettings:
    """Return the settings of a profile without a stored row.

    A recipe step defaults by the work type of its cube: ``generate`` starts
    paused with a single-item limit, while ``llm`` and ``local`` start
    automatically with a small queue batch. Recipe goals and thresholds start
    at zero. Legacy steps keep their historical defaults: generation follows
    the global generator goal and starts paused, text and assembly are local
    queue ticks that start automatically, and the uniq steps start with their
    own zero goal.

    Args:
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Legacy step name or dynamic recipe step id.
        config: Global generator goal and refill threshold for legacy steps.
        work_type: Work type of the cube for a recipe step; omitted for legacy
            steps.

    Returns:
        Effective default settings of the pair.
    """
    if work_type is not None:
        step_id = require_step_id(step)
        kind = WorkType(work_type)
        generated = kind is WorkType.GENERATE
        return StepSettings(
            profile_id=profile_id,
            step=step_id,
            mode=StepMode.MANUAL if generated else StepMode.AUTO,
            target=0,
            refill_at=0,
            limit=DEFAULT_LIMIT if generated else DEFAULT_QUEUE_LIMIT,
            max_errors=DEFAULT_MAX_ERRORS,
            max_idle_ticks=DEFAULT_MAX_IDLE_TICKS,
        )
    step = normalize_step(step)
    value = step_value(step)
    if value not in _LEGACY_VALUES:
        # A dynamic id without a work type can only be a conservative
        # read-only-style default: paused with a single-item budget.
        return StepSettings(
            profile_id=profile_id,
            step=step,
            mode=StepMode.MANUAL,
            target=0,
            refill_at=0,
            limit=DEFAULT_LIMIT,
            max_errors=DEFAULT_MAX_ERRORS,
            max_idle_ticks=DEFAULT_MAX_IDLE_TICKS,
        )
    legacy = StepName(value)
    queued = legacy in _QUEUE_STEPS
    gated = legacy in (StepName.UNIQ, StepName.UNIQ_QC)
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
    "MAX_STEP_ID_LENGTH",
    "STEP_ID_RE",
    "StepMode",
    "StepName",
    "StepSettings",
    "StepState",
    "TickOutcome",
    "TripVerdict",
    "block_of",
    "default_settings",
    "is_applicable",
    "is_safe_step_id",
    "normalize_step",
    "require_step_id",
    "step_value",
]
