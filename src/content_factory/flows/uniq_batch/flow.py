"""Scheduled uniq: render profile sources into their own run namespace."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from loguru import logger
from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import (
    GeneratorSettings,
    Settings,
    get_settings,
    load_generator_settings,
    prepare_data_dirs,
)
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.lock import (
    SOURCE_IMPORT_LOCK,
    UNIQ_LOCK,
    lock_path,
    try_acquire,
)
from content_factory.flows.schedule.flow import scheduled_run
from content_factory.flows.uniq_batch.batch import run_batch
from content_factory.flows.uniq_batch.prepare import (
    _UniqProfile,
    load_profiles,
    scheduled_uniq,
)
from content_factory.flows.uniq_batch.retry_sweep import supersede_retry_runs
from content_factory.schemas.generator.uniq_batch import BatchKind, UniqBatchOutcome
from content_factory.schemas.steps.settings import StepSettings, TickOutcome, step_value
from content_factory.services.generator import validate_count
from content_factory.services.steps import record_tick
from content_factory.services.stock import sync_stock


@flow(name="uniq_batch")
def uniq_batch(
    profiles: str = "",
    count: int = 1,
    scheduled_tick: bool | None = None,
    allow_unchecked_content_id: bool = False,
) -> str:
    """Render one uniq batch and return its outcome code.

    Two starts share the flow. A scheduled tick chooses the first
    ``shorts + uniqueization`` profile with an ``auto`` uniq step and a
    positive target, and renders exactly the deficit of that target:
    ``max(0, target - stock - active_claims - in_flight)``. It never starts a
    manual profile or a zero target, and an empty request is not an error. A
    manual run names its profiles explicitly and ignores the mode and target;
    ``count`` is its explicit parameter.

    Both starts hold the uniq lock and write ``run_kind = uniq`` rows, so a
    concurrent generation batch neither shares the lock, the run ids nor
    ``rotation.json``. The source lock is taken after the uniq lock, so the
    source set cannot change during missing-source checks, claims or rendering;
    a busy source lock ends the tick with ``source_busy`` and no claim.
    The external engine is checked before the first claim;
    an incompatible engine pauses the uniq step with a reason instead of
    producing a series of terminal item failures. An empty source queue ends
    the tick with an explicit reason and no empty run.

    Args:
        profiles: Comma-separated profile ids of a manual run.
        count: How many unique copies a manual run renders for every profile.
        scheduled_tick: Explicit schedule flag for tests; ``None`` — detect
            the current Prefect flow run with :func:`scheduled_run`.
        allow_unchecked_content_id: Manual canary flag of the run; the producer
            itself never accepts or rejects a copy by Content ID, the QC step
            owns that decision.

    Returns:
        A short outcome code for the Prefect run.
    """
    settings = get_settings()
    prepare_data_dirs(settings)
    generator_settings = load_generator_settings()
    superseded = supersede_retry_runs(settings.data_dir, generator_settings)
    if superseded:
        logger.bind(flow="uniq_batch", runs=superseded).info(
            "Uniq вытеснил retry-раны предыдущего тика: items ждут новый run"
        )
    scheduled = scheduled_run() if scheduled_tick is None else scheduled_tick
    if scheduled:
        return _scheduled(settings, generator_settings, allow_unchecked_content_id)
    validate_count(count)
    loaded = load_profiles(settings.data_dir, profiles)
    return _start(
        settings.data_dir,
        generator_settings,
        loaded,
        count,
        allow_unchecked_content_id=allow_unchecked_content_id,
    ).code


def _scheduled(
    settings: Settings,
    generator_settings: GeneratorSettings,
    allow_unchecked_content_id: bool = False,
) -> str:
    """Choose the target deficit of the tick and record its guard outcome."""
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    sync_stock(settings.data_dir)
    now = datetime.now(UTC)
    tick = scheduled_uniq(settings.data_dir, runtime.generator, now)
    if tick is None:
        logger.bind(flow="uniq_batch").info(
            "Uniq не запущен: нет auto-профиля shorts+uniqueization с целью; исход uniq_idle"
        )
        return "uniq_idle"
    if tick.count <= 0:
        _record_scheduled(settings.data_dir, tick.settings, TickOutcome.PROGRESS, now)
        logger.bind(
            flow="uniq_batch",
            profile_id=tick.profile.name,
            stock=tick.stock,
            target=tick.settings.target,
            active_claims=tick.active_claims,
            in_flight=tick.in_flight,
        ).info(
            "Uniq профиля {} не нужен: остаток {}, цель {}, активные копии {}, в работе {}; "
            "исход uniq_idle",
            tick.profile.name,
            tick.stock,
            tick.settings.target,
            tick.active_claims,
            tick.in_flight,
        )
        return "uniq_idle"
    try:
        result = _start(
            settings.data_dir,
            generator_settings,
            (tick.profile,),
            tick.count,
            allow_unchecked_content_id=allow_unchecked_content_id,
        )
    except Exception as ex:
        _record_scheduled(
            settings.data_dir,
            tick.settings,
            TickOutcome.FAILED,
            now,
            error=f"{type(ex).__name__}: {ex}",
        )
        raise
    outcome = result.tick
    if outcome is not None:
        _record_scheduled(settings.data_dir, tick.settings, outcome, now)
    return result.code


def _record_scheduled(
    data_dir: Path,
    settings: StepSettings,
    outcome: TickOutcome,
    now: datetime,
    *,
    error: str | None = None,
) -> None:
    """Record the guard outcome of one scheduled uniq tick, best effort.

    A database failure of the counter update must not abort the tick that
    already rendered its copies; the flow keeps the outcome code in its log.
    """
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        logger.bind(
            profile_id=settings.profile_id,
            step=step_value(settings.step),
            error=ex,
            error_type=type(ex).__name__,
        ).error("Не удалось записать исход тика uniq профиля {}", settings.profile_id)
        return
    try:
        record_tick(connection, settings, outcome, now=now, error=error)
    finally:
        connection.close()


def _start(
    data_dir: Path,
    settings: GeneratorSettings,
    loaded: tuple[_UniqProfile, ...],
    count: int,
    *,
    allow_unchecked_content_id: bool = False,
) -> UniqBatchOutcome:
    """Run the batch while the uniq lock is held."""
    lock = try_acquire(lock_path(data_dir / DB_DIR, UNIQ_LOCK))
    if lock is None:
        logger.bind(flow="uniq_batch").info("Uniq уже запущен; исход uniq_busy")
        return UniqBatchOutcome(BatchKind.BUSY, "uniq_busy")
    try:
        source_lock = try_acquire(lock_path(data_dir / DB_DIR, SOURCE_IMPORT_LOCK))
        if source_lock is None:
            logger.bind(flow="uniq_batch").info("Приём источников уже идёт; исход source_busy")
            return UniqBatchOutcome(BatchKind.BUSY, "source_busy")
        try:
            return run_batch(
                data_dir,
                settings,
                loaded,
                count,
                allow_unchecked_content_id=allow_unchecked_content_id,
            )
        finally:
            source_lock.release()
    finally:
        lock.release()


__all__ = ["uniq_batch"]
