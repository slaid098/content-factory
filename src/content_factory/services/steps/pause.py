"""Pause and mode changes of one production step.

A pause is not a guard trip: the counters stay as they are, but the pair moves
to ``manual`` and its trip reason names the incompatibility. The caller still
gets the critical alert of a stopped step, so a blocked step is not a silent
idle. Mode and reset writes live here with the pause: all three are one-row
adapters over the step settings and state.
"""

from __future__ import annotations

import contextlib
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.steps import get_settings as read_settings
from content_factory.db.steps import get_state, reset_state, upsert_settings, upsert_state
from content_factory.exceptions.errors import ProfileStorageError, ProfileValidationError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import WorkType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.registry import ProfileInfo
from content_factory.schemas.steps.api import StepView
from content_factory.schemas.steps.catalog import StepTarget
from content_factory.schemas.steps.settings import (
    StepMode,
    StepName,
    StepSettings,
    StepState,
    is_applicable,
    normalize_step,
    require_step_id,
)
from content_factory.services.cubes import CubeRegistry
from content_factory.services.profiles import get_profile
from content_factory.services.steps.catalog import (
    find_binding,
    profile_step_bindings,
)
from content_factory.utils.storage import log_storage_failure

_StepId = str | StepName


def _step_for_context(step: _StepId, work_type: WorkType | None) -> _StepId:
    """Keep recipe step ids as plain strings and normalize legacy names."""
    if work_type is not None:
        return require_step_id(step)
    return normalize_step(step)


def pause(
    connection: Connection,
    profile_id: str,
    step: _StepId,
    reason: str,
    *,
    config: GeneratorConfig,
    now: datetime,
    work_type: WorkType | None = None,
) -> StepSettings:
    """Pause one profile and step with an observable reason.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Legacy production step or dynamic recipe step id.
        reason: Why the step cannot continue automatically.
        config: Global generator goal and threshold for a missing row.
        now: Moment of the pause.
        work_type: Cube work type for the default of a recipe step.

    Returns:
        The effective settings after the pause.
    """
    from content_factory.services.steps.service import _notify_trip

    step = _step_for_context(step, work_type)
    step_id = require_step_id(step)
    current = read_settings(connection, profile_id, step, config, work_type)
    updated = replace(current, mode=StepMode.MANUAL)
    state = get_state(connection, profile_id, step)
    moment = now.isoformat()
    upsert_settings(connection, updated, moment)
    upsert_state(
        connection,
        profile_id,
        step,
        replace(state, tripped_at=moment, trip_reason=reason),
        moment,
    )
    connection.commit()
    logger.bind(
        profile_id=profile_id,
        step=step_id,
        reason=reason,
    ).warning("Шаг {} профиля {} поставлен на паузу: {}", step_id, profile_id, reason)
    _notify_trip(connection, current, reason, now)
    return updated


def pause_step(
    data_dir: Path,
    profile_id: str,
    step: _StepId,
    reason: str,
    *,
    config: GeneratorConfig,
    now: datetime | None = None,
    cubes: CubeRegistry | None = None,
) -> StepView:
    """Validate the profile, pause its step and return the effective view.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Legacy production step or dynamic recipe step id.
        reason: Why the step cannot continue automatically.
        config: Global generator goal and threshold for a missing row.
        now: Moment of the pause; defaults to UTC now.
        cubes: Optional cube registry for recipe validation.

    Returns:
        The effective settings and the current guard state.

    Raises:
        ProfileError: The profile is missing or malformed, or the step does
            not belong to it.
    """
    moment = now or datetime.now(UTC)
    target = _require_applicable(data_dir, profile_id, step, cubes=cubes)
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "остановить", subject="настройки шага")
        raise ProfileStorageError("не удалось остановить шаг") from ex
    try:
        updated = pause(
            connection,
            target.profile.id,
            target.step,
            reason,
            config=config,
            now=moment,
            work_type=target.work_type,
        )
        state = get_state(connection, target.profile.id, target.step)
    except DatabaseError as ex:
        log_storage_failure(ex, "остановить", subject="настройки шага")
        raise ProfileStorageError("не удалось остановить шаг") from ex
    finally:
        connection.close()
    return _view(updated, state, target.profile.public_id)


def set_mode(
    connection: Connection,
    profile_id: str,
    step: _StepId,
    mode: StepMode,
    *,
    config: GeneratorConfig,
    now: datetime,
    target: int | None = None,
    refill_at: int | None = None,
    work_type: WorkType | None = None,
) -> StepSettings:
    """Switch the mode of one profile and step and keep its other settings.

    The current row is read first and every other field is written back,
    because ``upsert_settings`` replaces the whole row. A uniq step may enter
    ``auto`` only with an effective positive target: without it the scheduler
    has nothing to refill, and a paid render must never start without a goal.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Legacy production step or dynamic recipe step id.
        mode: New mode.
        config: Global generator goal and threshold for a missing row.
        now: Moment of the change.
        target: New goal; ``None`` keeps the stored one.
        refill_at: New low-stock threshold; ``None`` keeps the stored one.
        work_type: Cube work type for the default of a recipe step.

    Returns:
        The effective settings after the change.

    Raises:
        ProfileValidationError: The uniq step would enter ``auto`` with a zero
            target.
    """
    step = _step_for_context(step, work_type)
    require_step_id(step)
    current = read_settings(connection, profile_id, step, config, work_type)
    updated = replace(
        current,
        mode=mode,
        target=current.target if target is None else target,
        refill_at=current.refill_at if refill_at is None else refill_at,
    )
    require_auto_target(step, updated)
    upsert_settings(connection, updated, now.isoformat())
    connection.commit()
    return updated


def require_auto_target(step: _StepId, settings: StepSettings) -> None:
    """Reject the automatic mode of a uniq step without a positive target."""
    if (
        isinstance(step, StepName)
        and step is StepName.UNIQ
        and settings.mode is StepMode.AUTO
        and settings.target <= 0
    ):
        raise ProfileValidationError("шаг uniq нельзя перевести в auto без цели больше нуля")


def reset(
    connection: Connection,
    profile_id: str,
    step: _StepId,
    *,
    config: GeneratorConfig,
    now: datetime,
    work_type: WorkType | None = None,
) -> StepSettings:
    """Clear the guard counters and restore the default mode of the step.

    Generation returns to ``auto``. The uniq canary returns to ``manual``:
    reset is the documented rollback after a trip and must not restart a paid
    external render by itself. A recipe step returns to ``auto`` as well.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Legacy production step or dynamic recipe step id.
        config: Global generator goal and threshold for a missing row.
        now: Moment of the change.
        work_type: Cube work type for the default of a recipe step.

    Returns:
        The effective settings after the reset; the state is empty.
    """
    step = _step_for_context(step, work_type)
    require_step_id(step)
    current = read_settings(connection, profile_id, step, config, work_type)
    updated = replace(current, mode=reset_mode(step))
    upsert_settings(connection, updated, now.isoformat())
    reset_state(connection, profile_id, step)
    connection.commit()
    return updated


def reset_mode(step: _StepId) -> StepMode:
    """Return the mode a reset restores for one step.

    The paid uniq render and its independent QC gate stay ``manual``: a reset
    is a rollback after a trip and must not restart external work by itself.
    """
    if isinstance(step, StepName) and step in (StepName.UNIQ, StepName.UNIQ_QC):
        return StepMode.MANUAL
    return StepMode.AUTO


def update_step_mode(
    data_dir: Path,
    profile_id: str,
    step: _StepId,
    mode: StepMode,
    *,
    config: GeneratorConfig,
    target: int | None = None,
    refill_at: int | None = None,
    now: datetime | None = None,
    cubes: CubeRegistry | None = None,
) -> StepView:
    """Validate the profile, switch its mode and return the effective view.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Legacy production step or dynamic recipe step id.
        mode: New mode.
        config: Global generator goal and threshold for a missing row.
        target: New goal; ``None`` keeps the stored one.
        refill_at: New low-stock threshold; ``None`` keeps the stored one.
            Values are written through the read-then-replace path, so the
            guard limits and the other fields of the row survive.
        now: Moment of the change; defaults to UTC now.
        cubes: Optional cube registry for recipe validation.

    Returns:
        The effective settings and the current guard state.

    Raises:
        ProfileError: The profile is missing or malformed, or the step does
            not belong to it.
        ProfileValidationError: The uniq step would enter ``auto`` with a zero
            target.
        ProfileStorageError: The settings cannot be written.
    """
    moment = now or datetime.now(UTC)
    target_step = _require_applicable(data_dir, profile_id, step, cubes=cubes)
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "сохранить", subject="настройки шагов")
        raise ProfileStorageError("не удалось сохранить настройки шага") from ex
    try:
        updated = set_mode(
            connection,
            target_step.profile.id,
            target_step.step,
            mode,
            config=config,
            now=moment,
            target=target,
            refill_at=refill_at,
            work_type=target_step.work_type,
        )
        state = get_state(connection, target_step.profile.id, target_step.step)
    except DatabaseError as ex:
        log_storage_failure(ex, "сохранить", subject="настройки шагов")
        raise ProfileStorageError("не удалось сохранить настройки шага") from ex
    finally:
        connection.close()
    return _view(updated, state, target_step.profile.public_id)


def update_profile_mode(
    data_dir: Path,
    profile_id: str,
    mode: StepMode,
    *,
    config: GeneratorConfig,
    target: int | None = None,
    now: datetime | None = None,
    cubes: CubeRegistry | None = None,
) -> tuple[StepView, ...]:
    """Switch every pipeline step of one profile in one transaction.

    A profile is started or paused as a whole: either every applicable step
    takes the new mode or none does. Steps outside the declared pipeline are
    never touched. An explicit target belongs to the uniq step only; the
    generation goal keeps its stored value. The uniq step enters ``auto`` only
    with a positive effective target: a paid render never starts without an
    explicit goal.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        mode: New mode of every pipeline step.
        config: Global generator goal and threshold for a missing row.
        target: New uniq goal; ``None`` keeps the stored one.
        now: Moment of the change; defaults to UTC now.
        cubes: Optional cube registry for recipe validation.

    Returns:
        Effective settings and guard state of every pipeline step.

    Raises:
        ProfileError: The profile is missing or malformed.
        ProfileValidationError: The uniq step would enter ``auto`` without a
            positive target.
        ProfileStorageError: The modes cannot be written.
    """
    moment = now or datetime.now(UTC)
    profile = get_profile(data_dir, profile_id)
    targets = _pipeline_steps(profile, cubes=cubes)
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "сохранить", subject="настройки шагов")
        raise ProfileStorageError("не удалось сохранить режим профиля") from ex
    try:
        current_settings = {
            item.step: read_settings(
                connection,
                profile.id,
                item.step,
                config,
                item.work_type,
            )
            for item in targets
        }
        updated_settings = _mode_changes(targets, current_settings, mode, target)
        views = _write_profile_modes(connection, profile, targets, updated_settings, moment)
        connection.commit()
    except DatabaseError as ex:
        with contextlib.suppress(DatabaseError):
            connection.rollback()
        log_storage_failure(ex, "сохранить", subject="режим профиля")
        raise ProfileStorageError("не удалось сохранить режим профиля") from ex
    finally:
        connection.close()
    return tuple(views)


def _mode_changes(
    targets: tuple[StepTarget, ...],
    current_settings: dict[_StepId, StepSettings],
    mode: StepMode,
    target: int | None,
) -> dict[_StepId, StepSettings]:
    """Apply the new mode and optional uniq target to every pipeline step."""
    updated = {
        item.step: replace(
            current_settings[item.step],
            mode=mode,
            target=(
                target
                if target is not None
                and isinstance(item.step, StepName)
                and item.step is StepName.UNIQ
                else current_settings[item.step].target
            ),
        )
        for item in targets
    }
    for item in targets:
        require_auto_target(item.step, updated[item.step])
    return updated


def _write_profile_modes(
    connection: Connection,
    profile: ProfileInfo,
    targets: tuple[StepTarget, ...],
    updated_settings: dict[_StepId, StepSettings],
    moment: datetime,
) -> list[StepView]:
    """Persist updated step settings and build their views."""
    views: list[StepView] = []
    for item in targets:
        updated = updated_settings[item.step]
        upsert_settings(connection, updated, moment.isoformat())
        views.append(
            _view(
                updated,
                get_state(connection, profile.id, item.step),
                profile.public_id,
            )
        )
    return views


def _pipeline_steps(
    profile: ProfileInfo,
    *,
    cubes: CubeRegistry | None = None,
) -> tuple[StepTarget, ...]:
    """Return every production step the profile declares."""
    bindings = profile_step_bindings(profile, cubes=cubes)
    if bindings:
        return tuple(
            StepTarget(
                profile=profile,
                step=binding.id,
                work_type=binding.work_type,
                recipe=True,
            )
            for binding in bindings
        )
    return tuple(
        StepTarget(profile=profile, step=step, work_type=None)
        for step in StepName
        if is_applicable(step, profile.pipeline)
    )


def _require_applicable(
    data_dir: Path,
    profile_id: str,
    step: _StepId,
    *,
    cubes: CubeRegistry | None = None,
) -> StepTarget:
    """Validate the profile and step and return the resolved target.

    Raises:
        ProfileError: The profile is missing or malformed, or the step does
            not belong to the profile recipe or legacy pipeline.
    """
    step_id = require_step_id(step)
    profile = get_profile(data_dir, profile_id)
    bindings = profile_step_bindings(profile, cubes=cubes)
    if bindings:
        binding = find_binding(bindings, step_id)
        if binding is not None:
            return StepTarget(
                profile=profile,
                step=binding.id,
                work_type=binding.work_type,
                recipe=True,
            )
        if step_id == StepName.GENERATION.value:
            return StepTarget(
                profile=profile,
                step=StepName.GENERATION,
                work_type=WorkType.GENERATE,
                recipe=True,
            )
        raise ProfileError(f"шаг {step_id!r} не входит в рецепт профиля {profile_id}")
    normalized = normalize_step(step)
    if not isinstance(normalized, StepName) or not is_applicable(normalized, profile.pipeline):
        raise ProfileError(f"шаг {step_id!r} не входит в pipeline профиля {profile_id}")
    return StepTarget(profile=profile, step=normalized, work_type=None)


def _view(
    settings: StepSettings,
    state: StepState,
    profile_id: str | None = None,
) -> StepView:
    """Build the API view of one profile and step."""
    return StepView(
        profile_id=profile_id or settings.profile_id,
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
    "StepTarget",
    "pause",
    "pause_step",
    "require_auto_target",
    "reset",
    "reset_mode",
    "set_mode",
    "update_profile_mode",
    "update_step_mode",
]
