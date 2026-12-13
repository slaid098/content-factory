"""Uniq canary decision of one profile refill tick.

The canary is independent of the generation decision: the same tick first
decides the generation batch and then checks whether the uniq step of a
profile in ``auto`` needs a render.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path

from loguru import logger
from prefect.deployments import run_deployment

from content_factory.constants import DB_DIR
from content_factory.db.lock import UNIQ_LOCK, lock_path, try_acquire
from content_factory.db.sources import count_available_sources
from content_factory.flows.profile_refill.outcome import record, success_outcome
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileInfo,
    ProfileType,
)
from content_factory.schemas.steps.settings import (
    StepMode,
    StepSettings,
    TickOutcome,
)

_Stock = dict[str, int]


def uniq_candidates(
    profiles: Iterable[ProfileInfo],
    step_settings: dict[str, StepSettings],
) -> tuple[StepSettings, ...]:
    """Return the uniq settings of profiles that may run the canary."""
    return tuple(
        settings
        for settings in (
            step_settings.get(profile.id)
            for profile in profiles
            if profile.profile_type is ProfileType.SHORTS
            and profile.method is ProductionMethod.UNIQUEIZATION
            and PipelineBlock.UNIQ in profile.pipeline
        )
        if settings is not None and settings.mode is StepMode.AUTO and settings.target > 0
    )


def run_uniq(
    connection: Connection,
    data_dir: Path,
    profiles: Iterable[ProfileInfo],
    step_settings: dict[str, StepSettings],
    before: _Stock,
    after: _Stock,
    starter: Callable[[str, int], None] | None,
    now: datetime,
) -> str | None:
    """Start the single canary uniq batch, or leave an explicit reason."""
    profiles = tuple(profiles)
    candidates = list(uniq_candidates(profiles, step_settings))
    if not candidates:
        return None
    if len(candidates) > 1:
        logger.bind(profiles=[item.profile_id for item in candidates]).warning(
            "Uniq canary: в режиме auto больше одного профиля; участвует первый"
        )
    settings = candidates[0]
    profile = _profile_of(profiles, settings.profile_id)
    stock = after.get(settings.profile_id, 0)
    if stock > settings.refill_at or stock >= settings.target:
        return _uniq_idle(connection, settings, stock, now)
    available = count_available_sources(connection, profile.language, settings.profile_id)
    if available == 0:
        return _uniq_no_sources(connection, settings, stock, now)
    lock = try_acquire(lock_path(data_dir / DB_DIR, UNIQ_LOCK))
    if lock is None:
        return _uniq_busy(connection, settings, stock, now)
    lock.release()
    return _start_canary(connection, settings, before, after, starter, now)


def _profile_of(profiles: Iterable[ProfileInfo], profile_id: str) -> ProfileInfo:
    """Return the registry profile by its full id."""
    return next(profile for profile in profiles if profile.id == profile_id)


def _uniq_idle(
    connection: Connection,
    settings: StepSettings,
    stock: int,
    now: datetime,
) -> str:
    """Record an uniq tick that already has enough ready copies."""
    record(connection, settings, TickOutcome.PROGRESS, now)
    logger.bind().info(
        "Uniq canary профиля {} не нужен: остаток {}, цель {}, порог {}; исход uniq_idle",
        settings.profile_id,
        stock,
        settings.target,
        settings.refill_at,
    )
    return "uniq_idle"


def _uniq_no_sources(
    connection: Connection,
    settings: StepSettings,
    stock: int,
    now: datetime,
) -> str:
    """Record an uniq tick that has no source copy to render."""
    record(connection, settings, TickOutcome.IDLE, now)
    logger.bind(profile_id=settings.profile_id).warning(
        "Uniq canary профиля {} не запущен: нет доступных source, остаток {}, "
        "цель {}; исход uniq_no_sources",
        settings.profile_id,
        stock,
        settings.target,
    )
    return f"uniq_no_sources:{settings.profile_id}"


def _uniq_busy(
    connection: Connection,
    settings: StepSettings,
    stock: int,
    now: datetime,
) -> str:
    """Record an uniq tick deferred because another uniq run owns the lock."""
    record(connection, settings, TickOutcome.NEUTRAL, now)
    logger.bind().info(
        "Uniq занят: canary профиля {} отложен, остаток {}, цель {}; исход uniq_busy",
        settings.profile_id,
        stock,
        settings.target,
    )
    return "uniq_busy"


def _start_canary(
    connection: Connection,
    settings: StepSettings,
    before: _Stock,
    after: _Stock,
    starter: Callable[[str, int], None] | None,
    now: datetime,
) -> str:
    """Start the canary deployment and record its tick."""
    start = starter or _start_uniq_deployment
    count = settings.target - after.get(settings.profile_id, 0)
    try:
        start(settings.profile_id, count)
    except Exception as ex:
        return _canary_start_failed(connection, settings, count, now, ex)
    grew = after.get(settings.profile_id, 0) > before.get(settings.profile_id, 0)
    verdict = record(
        connection,
        settings,
        success_outcome(connection, settings, grew),
        now,
    )
    _log_canary_started(settings, count)
    return "uniq_trip" if verdict.reason is not None else f"uniq_started:{settings.profile_id}"


def _canary_start_failed(
    connection: Connection,
    settings: StepSettings,
    count: int,
    now: datetime,
    error: Exception,
) -> str:
    """Record a failed canary start and return its tick code."""
    logger.bind().error(
        "Не удалось запустить uniq canary профиля {}: {}: {}; исход uniq_start_failed",
        settings.profile_id,
        type(error).__name__,
        error,
    )
    verdict = record(
        connection,
        settings,
        TickOutcome.FAILED,
        now,
        error=f"{type(error).__name__}: {error}",
    )
    return "uniq_trip" if verdict.reason is not None else "uniq_start_failed"


def _log_canary_started(settings: StepSettings, count: int) -> None:
    """Log the started canary with its goal numbers."""
    logger.bind().info(
        "Запущен uniq canary профиля {}: остаток {}, цель {}, порог {}, нужно {}; "
        "исход uniq_started",
        settings.profile_id,
        settings.target - count,
        settings.target,
        settings.refill_at,
        count,
    )


def _start_uniq_deployment(profile_id: str, count: int) -> None:
    """Create a ``uniq_batch`` flow run without waiting for its end."""
    run_deployment(
        "uniq_batch/uniq_batch",
        parameters={"profiles": profile_id, "count": count},
        timeout=0,
    )


__all__ = ["run_uniq", "uniq_candidates"]
