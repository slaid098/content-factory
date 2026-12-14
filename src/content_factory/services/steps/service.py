"""Tick service of production steps: counters, guard and mode changes.

The service records the outcome of one scheduled tick, advances the guard
counters, stops the profile with a trip and sends one Telegram alert. A
database or Telegram failure inside the guard is logged and never interrupts
the production flow.
"""

from __future__ import annotations

import contextlib
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import get_settings
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.runtime_state import load_alert_times, save_alert_time
from content_factory.db.steps import get_settings as read_settings
from content_factory.db.steps import get_state, reset_state, upsert_settings, upsert_state
from content_factory.exceptions.errors import ConfigError, ProfileStorageError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.database.port import Connection
from content_factory.schemas.notify.alert import AlertKind
from content_factory.schemas.profiles.registry import PipelineBlock
from content_factory.schemas.steps.api import StepView
from content_factory.schemas.steps.settings import (
    StepMode,
    StepName,
    StepSettings,
    StepState,
    TickOutcome,
    TripVerdict,
    is_applicable,
)
from content_factory.services.notify.service import send_critical
from content_factory.services.profiles import get_profile, list_profiles
from content_factory.services.steps.guard import evaluate
from content_factory.services.steps.pause import pause, pause_step
from content_factory.utils.storage import log_storage_failure


def record_tick(
    connection: Connection,
    settings: StepSettings,
    outcome: TickOutcome,
    *,
    now: datetime,
    error: str | None = None,
) -> TripVerdict:
    """Record one tick of a profile and step and apply the guard.

    ``SKIPPED`` and ``NEUTRAL`` move only ``last_tick_at``; ``SUCCESS`` and
    ``PROGRESS`` reset the counters; ``IDLE`` and ``FAILED`` increment them.
    A reached limit switches the pair to ``manual`` and sends a critical
    alert. A database failure is logged and reported as "continue".

    Args:
        connection: Open connection to the operational database.
        settings: Effective settings of the pair.
        outcome: What the tick did.
        now: Moment of the tick.
        error: Text of the failure for a ``FAILED`` tick.

    Returns:
        The guard verdict; ``reason`` is set when the step was stopped.
    """
    try:
        return _record_tick(connection, settings, outcome, now=now, error=error)
    except DatabaseError as ex:
        logger.bind(
            profile_id=settings.profile_id,
            step=settings.step.value,
            error=ex,
            error_type=type(ex).__name__,
        ).error(
            "Не удалось записать исход тика шага {} профиля {}",
            settings.step.value,
            settings.profile_id,
        )
        return TripVerdict()


def set_mode(
    connection: Connection,
    profile_id: str,
    step: StepName,
    mode: StepMode,
    *,
    config: GeneratorConfig,
    now: datetime,
) -> StepSettings:
    """Switch the mode of one profile and step and keep its other settings.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Production step whose mode changes.
        mode: New mode.
        config: Global generator goal and threshold for a missing row.
        now: Moment of the change.

    Returns:
        The effective settings after the change.
    """
    current = read_settings(connection, profile_id, step, config)
    updated = replace(current, mode=mode)
    upsert_settings(connection, updated, now.isoformat())
    connection.commit()
    return updated


def reset(
    connection: Connection,
    profile_id: str,
    step: StepName,
    *,
    config: GeneratorConfig,
    now: datetime,
) -> StepSettings:
    """Clear the guard counters and restore the default mode of the step.

    Generation returns to ``auto``. The uniq canary returns to ``manual``:
    reset is the documented rollback after a trip and must not restart a paid
    external render by itself.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Production step to reset.
        config: Global generator goal and threshold for a missing row.
        now: Moment of the change.

    Returns:
        The effective settings after the reset; the state is empty.
    """
    current = read_settings(connection, profile_id, step, config)
    updated = replace(current, mode=_reset_mode(step))
    upsert_settings(connection, updated, now.isoformat())
    reset_state(connection, profile_id, step)
    connection.commit()
    return updated


def _reset_mode(step: StepName) -> StepMode:
    """Return the mode a reset restores for one step."""
    return StepMode.MANUAL if step is StepName.UNIQ else StepMode.AUTO


def list_step_views(
    data_dir: Path,
    config: GeneratorConfig,
) -> tuple[StepView, ...]:
    """Return every registry profile and production step with its guard state.

    Rows of profiles that no longer exist in ``app_data`` are not returned.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        config: Global generator goal and threshold for missing rows.

    Returns:
        One view per profile and step, in profile id and step order.
    """
    profiles = list_profiles(data_dir)
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "прочитать", subject="настройки шагов")
        raise ProfileStorageError("не удалось прочитать настройки шагов") from ex
    try:
        return tuple(
            _view(
                read_settings(connection, profile.id, step, config),
                get_state(connection, profile.id, step),
            )
            for profile in profiles
            for step in StepName
            if is_applicable(step, profile.pipeline)
        )
    except DatabaseError as ex:
        log_storage_failure(ex, "прочитать", subject="настройки шагов")
        raise ProfileStorageError("не удалось прочитать настройки шагов") from ex
    finally:
        connection.close()


def update_step_mode(
    data_dir: Path,
    profile_id: str,
    step: StepName,
    mode: StepMode,
    *,
    config: GeneratorConfig,
    now: datetime | None = None,
) -> StepView:
    """Validate the profile, switch its mode and return the effective view.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Production step whose mode changes.
        mode: New mode.
        config: Global generator goal and threshold for a missing row.
        now: Moment of the change; defaults to UTC now.

    Returns:
        The effective settings and the current guard state.

    Raises:
        ProfileError: The profile is missing or malformed.
    """
    moment = now or datetime.now(UTC)
    _require_applicable(data_dir, profile_id, step)
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "сохранить", subject="настройки шагов")
        raise ProfileStorageError("не удалось сохранить настройки шага") from ex
    try:
        updated = set_mode(connection, profile_id, step, mode, config=config, now=moment)
        state = get_state(connection, profile_id, step)
    except DatabaseError as ex:
        log_storage_failure(ex, "сохранить", subject="настройки шагов")
        raise ProfileStorageError("не удалось сохранить настройки шага") from ex
    finally:
        connection.close()
    return _view(updated, state)


def update_profile_mode(
    data_dir: Path,
    profile_id: str,
    mode: StepMode,
    *,
    config: GeneratorConfig,
    now: datetime | None = None,
) -> tuple[StepView, ...]:
    """Switch every pipeline step of one profile in one transaction.

    A profile is started or paused as a whole: either every applicable step
    takes the new mode or none does. Steps outside the declared pipeline are
    never touched.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        mode: New mode of every pipeline step.
        config: Global generator goal and threshold for a missing row.
        now: Moment of the change; defaults to UTC now.

    Returns:
        Effective settings and guard state of every pipeline step.

    Raises:
        ProfileError: The profile is missing or malformed.
        ProfileStorageError: The modes cannot be written.
    """
    moment = now or datetime.now(UTC)
    profile = get_profile(data_dir, profile_id)
    steps = _pipeline_steps(profile.pipeline)
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "сохранить", subject="настройки шагов")
        raise ProfileStorageError("не удалось сохранить режим профиля") from ex
    try:
        views: list[StepView] = []
        for step in steps:
            current = read_settings(connection, profile_id, step, config)
            updated = replace(current, mode=mode)
            upsert_settings(connection, updated, moment.isoformat())
            views.append(_view(updated, get_state(connection, profile_id, step)))
        connection.commit()
    except DatabaseError as ex:
        with contextlib.suppress(DatabaseError):
            connection.rollback()
        log_storage_failure(ex, "сохранить", subject="режим профиля")
        raise ProfileStorageError("не удалось сохранить режим профиля") from ex
    finally:
        connection.close()
    return tuple(views)


def reset_step(
    data_dir: Path,
    profile_id: str,
    step: StepName,
    *,
    config: GeneratorConfig,
    now: datetime | None = None,
) -> StepView:
    """Validate the profile, clear its guard and restore its default mode.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Production step to reset.
        config: Global generator goal and threshold for a missing row.
        now: Moment of the change; defaults to UTC now.

    Returns:
        The effective settings and the cleared guard state; generation is
        ``auto`` again, the uniq canary stays ``manual``.

    Raises:
        ProfileError: The profile is missing or malformed.
    """
    moment = now or datetime.now(UTC)
    _require_applicable(data_dir, profile_id, step)
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "сбросить", subject="настройки шагов")
        raise ProfileStorageError("не удалось сбросить настройки шага") from ex
    try:
        updated = reset(connection, profile_id, step, config=config, now=moment)
        state = get_state(connection, profile_id, step)
    except DatabaseError as ex:
        log_storage_failure(ex, "сбросить", subject="настройки шагов")
        raise ProfileStorageError("не удалось сбросить настройки шага") from ex
    finally:
        connection.close()
    return _view(updated, state)


def reset_profile(
    data_dir: Path,
    profile_id: str,
    *,
    config: GeneratorConfig,
    now: datetime | None = None,
) -> tuple[StepView, ...]:
    """Clear the guard of every pipeline step in one transaction.

    A profile is returned to work as a whole: every step gets the mode a
    single reset restores (``auto``, or ``manual`` for the paid uniq step) and
    an empty guard state. Steps outside the declared pipeline are untouched.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        config: Global generator goal and threshold for a missing row.
        now: Moment of the change; defaults to UTC now.

    Returns:
        Effective settings and cleared guard state of every pipeline step.

    Raises:
        ProfileError: The profile is missing or malformed.
        ProfileStorageError: The settings cannot be written.
    """
    moment = now or datetime.now(UTC)
    profile = get_profile(data_dir, profile_id)
    steps = _pipeline_steps(profile.pipeline)
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "сбросить", subject="настройки шагов")
        raise ProfileStorageError("не удалось сбросить настройки профиля") from ex
    try:
        views: list[StepView] = []
        for step in steps:
            current = read_settings(connection, profile_id, step, config)
            updated = replace(current, mode=_reset_mode(step))
            upsert_settings(connection, updated, moment.isoformat())
            reset_state(connection, profile_id, step)
            views.append(_view(updated, get_state(connection, profile_id, step)))
        connection.commit()
    except DatabaseError as ex:
        with contextlib.suppress(DatabaseError):
            connection.rollback()
        log_storage_failure(ex, "сбросить", subject="настройки шагов")
        raise ProfileStorageError("не удалось сбросить настройки профиля") from ex
    finally:
        connection.close()
    return tuple(views)


def _pipeline_steps(pipeline: tuple[PipelineBlock, ...]) -> tuple[StepName, ...]:
    """Return every production step the pipeline declares."""
    return tuple(step for step in StepName if is_applicable(step, pipeline))


def _require_applicable(data_dir: Path, profile_id: str, step: StepName) -> None:
    """Reject a step the profile pipeline does not declare.

    Raises:
        ProfileError: The profile is missing or malformed, or its pipeline
            has no block for the step.
    """
    profile = get_profile(data_dir, profile_id)
    if not is_applicable(step, profile.pipeline):
        raise ProfileError(f"шаг {step.value!r} не входит в pipeline профиля {profile_id}")


def _record_tick(
    connection: Connection,
    settings: StepSettings,
    outcome: TickOutcome,
    *,
    now: datetime,
    error: str | None,
) -> TripVerdict:
    """Advance the state, persist it and apply a trip when the guard fires."""
    state = get_state(connection, settings.profile_id, settings.step)
    updated = _advance(state, outcome, now)
    # A skipped or neutral tick never changes the counters, so it cannot trip
    # the guard again: without this, every scheduled tick of an already
    # stopped profile would alert anew.
    verdict = (
        TripVerdict()
        if outcome in (TickOutcome.SKIPPED, TickOutcome.NEUTRAL)
        else evaluate(settings, updated)
    )
    moment = now.isoformat()
    if verdict.reason is not None:
        updated = replace(updated, tripped_at=moment, trip_reason=verdict.reason)
    upsert_state(connection, settings.profile_id, settings.step, updated, moment)
    if verdict.reason is not None:
        upsert_settings(connection, replace(settings, mode=StepMode.MANUAL), moment)
    connection.commit()
    if outcome is TickOutcome.FAILED and error:
        logger.bind(
            profile_id=settings.profile_id,
            step=settings.step.value,
            error=error,
        ).warning(
            "Тик шага {} профиля {} завершился ошибкой: {}",
            settings.step.value,
            settings.profile_id,
            error,
        )
    if verdict.reason is None:
        return verdict
    logger.bind(
        profile_id=settings.profile_id,
        step=settings.step.value,
        reason=verdict.reason,
    ).warning(
        "Шаг {} профиля {} остановлен: {}",
        settings.step.value,
        settings.profile_id,
        verdict.reason,
    )
    _notify_trip(connection, settings, verdict.reason, now)
    return verdict


def _advance(state: StepState, outcome: TickOutcome, now: datetime) -> StepState:
    """Return the state after one tick of the given outcome."""
    moment = now.isoformat()
    if outcome in (TickOutcome.SKIPPED, TickOutcome.NEUTRAL):
        return replace(state, last_tick_at=moment)
    if outcome is TickOutcome.SUCCESS:
        return replace(
            state,
            error_streak=0,
            idle_ticks=0,
            last_tick_at=moment,
            last_success_at=moment,
            last_progress_at=moment,
        )
    if outcome is TickOutcome.PROGRESS:
        return replace(
            state,
            error_streak=0,
            idle_ticks=0,
            last_tick_at=moment,
            last_progress_at=moment,
        )
    if outcome is TickOutcome.IDLE:
        return replace(state, idle_ticks=state.idle_ticks + 1, last_tick_at=moment)
    return replace(state, error_streak=state.error_streak + 1, last_tick_at=moment)


def _notify_trip(
    connection: Connection,
    settings: StepSettings,
    reason: str,
    now: datetime,
) -> None:
    """Send one critical alert about a stopped step, best effort."""
    text = (
        f"шаг {settings.step.value} профиля {settings.profile_id} остановлен: {reason}; "
        "режим переведён в manual"
    )
    try:
        sent = _send_trip_alert(connection, text, now)
    except (OSError, ConfigError, DatabaseError) as ex:
        logger.bind(
            profile_id=settings.profile_id,
            step=settings.step.value,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось отправить алерт остановки шага {}", settings.step.value)
        return
    if sent is None:
        return
    try:
        save_alert_time(connection, AlertKind.STEP_TRIPPED.value, sent)
    except DatabaseError as ex:
        logger.bind(
            profile_id=settings.profile_id,
            step=settings.step.value,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось сохранить время алерта остановки шага {}", settings.step.value)


def _send_trip_alert(connection: Connection, text: str, now: datetime) -> datetime | None:
    """Deliver the trip alert through the shared critical-alert service."""
    app_settings = get_settings()
    runtime = load_runtime_config(
        app_settings.data_dir / CONFIG_DIR / CONFIG_FILENAME,
        seed=False,
    )
    return send_critical(
        AlertKind.STEP_TRIPPED,
        text,
        settings=app_settings,
        last_sent=load_alert_times(connection),
        cooldown=runtime.alerts.cooldown,
        now=now,
    )


def _view(settings: StepSettings, state: StepState) -> StepView:
    """Build the API view of one profile and step."""
    return StepView(
        profile_id=settings.profile_id,
        step=settings.step,
        mode=settings.mode,
        target=settings.target,
        refill_at=settings.refill_at,
        limit=settings.limit,
        error_streak=state.error_streak,
        idle_ticks=state.idle_ticks,
        tripped_at=state.tripped_at,
        trip_reason=state.trip_reason,
        last_success_at=state.last_success_at,
    )


__all__ = [
    "list_step_views",
    "pause",
    "pause_step",
    "record_tick",
    "reset",
    "reset_step",
    "set_mode",
    "update_step_mode",
]
