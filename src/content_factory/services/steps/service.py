"""Tick service of production steps: counters, guard and mode changes.

The service records the outcome of one scheduled tick, advances the guard
counters, stops the profile with a trip and sends one Telegram alert. A
database or Telegram failure inside the guard is logged and never interrupts
the production flow.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loguru import logger
from prefect.deployments import run_deployment

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import get_settings
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db import steps as step_store
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.runtime_state import load_alert_times, save_alert_time
from content_factory.db.steps import get_photo_goal, get_state, move_photo_goal, upsert_settings
from content_factory.exceptions.errors import (
    ConfigError,
    ProfileStorageError,
    StepRunError,
)
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import WorkType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.notify.alert import AlertKind
from content_factory.schemas.steps.api import StepRunResponse, StepView
from content_factory.schemas.steps.settings import (
    StepMode,
    StepName,
    StepSettings,
    StepState,
    TickOutcome,
    TripVerdict,
    is_applicable,
    require_step_id,
    step_value,
)
from content_factory.services.notify.service import send_critical
from content_factory.services.profiles import get_profile, list_profiles
from content_factory.services.steps.catalog import (
    find_binding,
    profile_step_bindings,
)
from content_factory.services.steps.guard import evaluate
from content_factory.services.steps.pause import (
    _pipeline_steps,
    _require_applicable,
    _view,
    pause,
    pause_step,
    reset,
    reset_mode,
    set_mode,
    update_profile_mode,
    update_step_mode,
)
from content_factory.utils.storage import log_storage_failure

_TICK_DEPLOYMENTS: Mapping[WorkType, str] = {
    WorkType.LLM: "llm_tick/llm_tick",
    WorkType.LOCAL: "local_tick/local_tick",
    WorkType.GENERATE: "generate_tick/generate_tick",
}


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
        step_id = step_value(settings.step)
        logger.bind(
            profile_id=settings.profile_id,
            step=step_id,
            error=ex,
            error_type=type(ex).__name__,
        ).error(
            "Не удалось записать исход тика шага {} профиля {}",
            step_id,
            settings.profile_id,
        )
        return TripVerdict()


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
        views: list[StepView] = []
        for profile in profiles:
            try:
                bindings = profile_step_bindings(profile)
            except ProfileError as ex:
                logger.bind(profile_id=profile.id, error=ex).warning(
                    "Профиль {} пропущен: {}", profile.id, ex
                )
                continue
            if bindings:
                for binding in bindings:
                    views.append(
                        _view(
                            step_store.get_settings(
                                connection,
                                profile.id,
                                binding.id,
                                config,
                                binding.work_type,
                            ),
                            get_state(connection, profile.id, binding.id),
                            profile.public_id,
                        )
                    )
                continue
            for step in StepName:
                if not is_applicable(step, profile.pipeline):
                    continue
                views.append(
                    _view(
                        step_store.get_settings(connection, profile.id, step, config),
                        get_state(connection, profile.id, step),
                        profile.public_id,
                    )
                )
        return tuple(views)
    except DatabaseError as ex:
        log_storage_failure(ex, "прочитать", subject="настройки шагов")
        raise ProfileStorageError("не удалось прочитать настройки шагов") from ex
    finally:
        connection.close()


def reset_step(
    data_dir: Path,
    profile_id: str,
    step: str | StepName,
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
    target = _require_applicable(data_dir, profile_id, step)
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "сбросить", subject="настройки шагов")
        raise ProfileStorageError("не удалось сбросить настройки шага") from ex
    try:
        updated = reset(
            connection,
            target.profile.id,
            target.step,
            config=config,
            now=moment,
            work_type=target.work_type,
        )
        state = get_state(connection, target.profile.id, target.step)
    except DatabaseError as ex:
        log_storage_failure(ex, "сбросить", subject="настройки шагов")
        raise ProfileStorageError("не удалось сбросить настройки шага") from ex
    finally:
        connection.close()
    return _view(updated, state, target.profile.public_id)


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
    targets = _pipeline_steps(profile)
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "сбросить", subject="настройки шагов")
        raise ProfileStorageError("не удалось сбросить настройки профиля") from ex
    try:
        views: list[StepView] = []
        for target in targets:
            current = step_store.get_settings(
                connection,
                profile.id,
                target.step,
                config,
                target.work_type,
            )
            updated = replace(current, mode=reset_mode(target.step))
            upsert_settings(connection, updated, moment.isoformat())
            step_store.reset_state(connection, profile.id, target.step)
            views.append(
                _view(
                    updated,
                    get_state(connection, profile.id, target.step),
                    profile.public_id,
                )
            )
        connection.commit()
    except DatabaseError as ex:
        with contextlib.suppress(DatabaseError):
            connection.rollback()
        log_storage_failure(ex, "сбросить", subject="настройки шагов")
        raise ProfileStorageError("не удалось сбросить настройки профиля") from ex
    finally:
        connection.close()
    return tuple(views)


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
    step_store.upsert_state(connection, settings.profile_id, settings.step, updated, moment)
    if verdict.reason is not None:
        upsert_settings(connection, replace(settings, mode=StepMode.MANUAL), moment)
    connection.commit()
    step_id = step_value(settings.step)
    if outcome is TickOutcome.FAILED and error:
        logger.bind(
            profile_id=settings.profile_id,
            step=step_id,
            error=error,
        ).warning(
            "Тик шага {} профиля {} завершился ошибкой: {}",
            step_id,
            settings.profile_id,
            error,
        )
    if verdict.reason is None:
        return verdict
    logger.bind(
        profile_id=settings.profile_id,
        step=step_id,
        reason=verdict.reason,
    ).warning(
        "Шаг {} профиля {} остановлен: {}",
        step_id,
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
    step_id = step_value(settings.step)
    text = (
        f"шаг {step_id} профиля {settings.profile_id} остановлен: {reason}; "
        "режим переведён в manual"
    )
    try:
        sent = _send_trip_alert(connection, text, now)
    except (OSError, ConfigError, DatabaseError) as ex:
        logger.bind(
            profile_id=settings.profile_id,
            step=step_id,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось отправить алерт остановки шага {}", step_id)
        return
    if sent is None:
        return
    try:
        save_alert_time(connection, AlertKind.STEP_TRIPPED.value, sent)
    except DatabaseError as ex:
        logger.bind(
            profile_id=settings.profile_id,
            step=step_id,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось сохранить время алерта остановки шага {}", step_id)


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


def run_step(
    data_dir: Path,
    profile_id: str,
    step: str | StepName,
    *,
    starter: Callable[..., Any] | None = None,
) -> StepRunResponse:
    """Start one recipe step manually through its tick deployment.

    The deployment is chosen by the cube work type of the step: ``llm``,
    ``local`` or ``generate``. The run is started with ``scheduled_tick=False``
    and filters for one profile and step, so it executes even when the step is
    in ``manual`` mode and does not touch the guard. Existing flow runs are
    never cancelled or deleted.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_1``.
        step: Recipe step id.
        starter: Deployment starter with the signature of
            ``prefect.deployments.run_deployment``; the default is Prefect.

    Returns:
        Accepted run descriptor with the created flow run id when available.

    Raises:
        ValueError: The step id is empty, unsafe or too long.
        ProfileError: The profile is missing, has no recipe, or the step is
            not a recipe step of the profile.
        StepRunError: The deployment starter failed.
    """
    step_id = require_step_id(step)
    if step_id in {name.value for name in StepName}:
        raise ProfileError(f"шаг {step_id!r} не является шагом рецепта")
    profile = get_profile(data_dir, profile_id)
    bindings = profile_step_bindings(profile)
    binding = find_binding(bindings, step_id)
    if binding is None:
        raise ProfileError(f"шаг {step_id!r} не входит в рецепт профиля {profile_id}")
    deployment = _TICK_DEPLOYMENTS.get(binding.work_type)
    if deployment is None:
        raise ProfileError(f"для шага {step_id!r} нет deployment тика")
    parameters = {
        "scheduled_tick": False,
        "profile": profile.id,
        "step": binding.id,
    }
    start = starter if starter is not None else run_deployment
    try:
        result = start(deployment, parameters=parameters, timeout=0)
    except Exception as ex:
        logger.bind(
            profile_id=profile.id,
            step=binding.id,
            deployment=deployment,
            error=ex,
            error_type=type(ex).__name__,
        ).error("Не удалось запустить ручной тик шага {} профиля {}", binding.id, profile.id)
        raise StepRunError(str(ex)) from ex
    return StepRunResponse(
        profile_id=profile.public_id,
        step=binding.id,
        flow_run_id=_flow_run_id(result),
    )


def _flow_run_id(result: object) -> str | None:
    """Extract a flow run id from a Prefect response or a test double."""
    if result is None:
        return None
    if isinstance(result, str):
        return result or None
    value = result.get("id") if isinstance(result, Mapping) else getattr(result, "id", None)
    return None if value is None else str(value)


__all__ = [
    "get_photo_goal",
    "list_step_views",
    "move_photo_goal",
    "pause",
    "pause_step",
    "record_tick",
    "reset",
    "reset_profile",
    "reset_step",
    "run_step",
    "set_mode",
    "update_profile_mode",
    "update_step_mode",
]
