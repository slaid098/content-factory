"""Generation half of one profile refill tick.

The flow entry delegates here for the chosen generation batch: the module
starts the deployment, records the guard outcome and logs the decision. The
uniq step is an independent flow with its own schedule and never passes
through this tick.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path

from loguru import logger
from prefect.deployments import run_deployment

from content_factory.constants import DB_DIR
from content_factory.db.lock import GENERATOR_LOCK, lock_path, try_acquire
from content_factory.db.stock import count_ready
from content_factory.flows.profile_refill.outcome import record, success_outcome
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.decision import RefillDecision
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileInfo,
    ProfileType,
    content_type_of,
)
from content_factory.schemas.steps.settings import (
    StepMode,
    StepSettings,
    TickOutcome,
)
from content_factory.services.profiles import title_policy

_Stock = dict[str, int]


def _generation_code(
    connection: Connection,
    data_dir: Path,
    decision: RefillDecision | None,
    step_settings: dict[str, StepSettings],
    gen_participants: tuple[StepSettings, ...],
    before: _Stock,
    after: _Stock,
    starter: Callable[[str, int, ContentType], None] | None,
    now: datetime,
) -> str:
    """Record and start the generation part of the tick."""
    if decision is None:
        record_all(connection, gen_participants, TickOutcome.PROGRESS, now)
        return "idle" if gen_participants else "disabled"
    return run_decision(
        connection,
        data_dir,
        decision,
        step_settings[decision.profile_id],
        before,
        after,
        starter,
        now,
    )


def participants(
    profiles: Iterable[ProfileInfo],
    step_settings: dict[str, StepSettings],
) -> tuple[StepSettings, ...]:
    """Return the generation settings that may start automatically."""
    return tuple(
        settings
        for settings in (
            step_settings.get(profile.id)
            for profile in profiles
            if profile.method in (ProductionMethod.GENERATION, ProductionMethod.PROGRAMMATIC)
            and PipelineBlock.GENERATION in profile.pipeline
        )
        if settings is not None and settings.mode is StepMode.AUTO and settings.target > 0
    )


def counts(
    connection: Connection,
    profiles: Iterable[ProfileInfo],
    db_path: Path,
) -> _Stock:
    """Return the ready stock of every profile by its own content type."""
    return {
        profile.id: count_ready(
            connection,
            db_path,
            profile.id,
            needs_title=(
                profile.profile_type is ProfileType.SHORTS
                and title_policy(profile.delivery.title).needs_generation
            ),
            content_type=content_type_of(profile.profile_type),
        )
        for profile in profiles
    }


def record_all(
    connection: Connection,
    settings: Iterable[StepSettings],
    outcome: TickOutcome,
    now: datetime,
) -> None:
    """Record one outcome for every participating profile."""
    for item in settings:
        record(connection, item, outcome, now)


def run_decision(
    connection: Connection,
    data_dir: Path,
    decision: RefillDecision,
    settings: StepSettings,
    before: _Stock,
    after: _Stock,
    starter: Callable[[str, int, ContentType], None] | None,
    now: datetime,
) -> str:
    """Start the chosen batch, record the tick and apply the guard."""
    grew = _stock_grew(decision, before, after)
    lock = try_acquire(lock_path(data_dir / DB_DIR, GENERATOR_LOCK))
    if lock is None:
        _record_busy(connection, decision, settings, now)
        return "generator_busy"
    lock.release()
    return _start_decision(connection, decision, settings, grew, starter, now)


def _record_busy(
    connection: Connection,
    decision: RefillDecision,
    settings: StepSettings,
    now: datetime,
) -> None:
    """Record a generator tick deferred by the live generation lock."""
    record(connection, settings, TickOutcome.NEUTRAL, now)
    logger.bind().info(
        "Генератор занят: добор профиля {} ({}) отложен, остаток {}, цель {}, порог {}, "
        "нужно {}; исход generator_busy",
        decision.profile_id,
        decision.content_type.value,
        decision.target - decision.count,
        decision.target,
        decision.refill_at,
        decision.count,
    )


def _start_decision(
    connection: Connection,
    decision: RefillDecision,
    settings: StepSettings,
    grew: bool,
    starter: Callable[[str, int, ContentType], None] | None,
    now: datetime,
) -> str:
    """Start one selected batch and record its outcome."""
    start = starter or _start_deployment
    code: str
    outcome: TickOutcome
    error: str | None
    try:
        start(decision.profile_id, decision.count, decision.content_type)
    except Exception as ex:
        code, outcome, error = _start_failure(decision, ex)
    else:
        code = f"started:{decision.profile_id}"
        outcome = success_outcome(connection, settings, grew)
        error = None
        _log_started(decision)
    verdict = record(connection, settings, outcome, now, error=error)
    return f"trip:{decision.profile_id}" if verdict.reason is not None else code


def _start_failure(
    decision: RefillDecision,
    error: Exception,
) -> tuple[str, TickOutcome, str]:
    """Log a failed batch start and return its code, outcome and error text."""
    logger.bind().error(
        "Не удалось запустить добор профиля {} ({}): {}: {}; исход start_failed",
        decision.profile_id,
        decision.content_type.value,
        type(error).__name__,
        error,
    )
    return "start_failed", TickOutcome.FAILED, f"{type(error).__name__}: {error}"


def _log_started(decision: RefillDecision) -> None:
    """Log the started batch with its goal numbers."""
    logger.bind().info(
        "Запущен добор профиля {} ({}): остаток {}, цель {}, порог {}, нужно {}; исход started",
        decision.profile_id,
        decision.content_type.value,
        decision.target - decision.count,
        decision.target,
        decision.refill_at,
        decision.count,
    )


def _stock_grew(decision: RefillDecision, before: _Stock, after: _Stock) -> bool:
    """Return whether the chosen profile gained stock since the last tick."""
    return after.get(decision.profile_id, 0) > before.get(decision.profile_id, 0)


def _start_deployment(
    profile_id: str,
    count: int,
    content_type: ContentType,
) -> None:
    """Create a ``generate_batch`` flow run without waiting for its end."""
    run_deployment(
        "generate_batch/generate_batch",
        parameters={
            "profiles": profile_id,
            "count": count,
            "content_type": content_type.value,
        },
        timeout=0,
    )


__all__ = ["counts", "participants", "run_decision", "record_all"]
