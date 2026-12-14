"""Pause and mode changes of one production step.

A pause is not a guard trip: the counters stay as they are, but the pair moves
to ``manual`` and its trip reason names the incompatibility. The caller still
gets the critical alert of a stopped step, so a blocked step is not a silent
idle. Mode and reset writes live here with the pause: all three are one-row
adapters over the step settings and state.
"""

from __future__ import annotations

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
from content_factory.schemas.database.port import Connection
from content_factory.schemas.steps.api import StepView
from content_factory.schemas.steps.settings import (
    StepMode,
    StepName,
    StepSettings,
    is_applicable,
)
from content_factory.services.profiles import get_profile
from content_factory.utils.storage import log_storage_failure


def pause(
    connection: Connection,
    profile_id: str,
    step: StepName,
    reason: str,
    *,
    config: GeneratorConfig,
    now: datetime,
) -> StepSettings:
    """Pause one profile and step with an observable reason.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Production step to pause.
        reason: Why the step cannot continue automatically.
        config: Global generator goal and threshold for a missing row.
        now: Moment of the pause.

    Returns:
        The effective settings after the pause.
    """
    from content_factory.services.steps.service import _notify_trip

    current = read_settings(connection, profile_id, step, config)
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
        step=step.value,
        reason=reason,
    ).warning("Шаг {} профиля {} поставлен на паузу: {}", step.value, profile_id, reason)
    _notify_trip(connection, current, reason, now)
    return updated


def pause_step(
    data_dir: Path,
    profile_id: str,
    step: StepName,
    reason: str,
    *,
    config: GeneratorConfig,
    now: datetime | None = None,
) -> StepView:
    """Validate the profile, pause its step and return the effective view.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Production step to pause.
        reason: Why the step cannot continue automatically.
        config: Global generator goal and threshold for a missing row.
        now: Moment of the pause; defaults to UTC now.

    Returns:
        The effective settings and the current guard state.

    Raises:
        ProfileError: The profile is missing or malformed.
    """
    from content_factory.services.steps.service import _view

    moment = now or datetime.now(UTC)
    profile = get_profile(data_dir, profile_id)
    if not is_applicable(step, profile.pipeline):
        raise ProfileError(f"шаг {step.value!r} не входит в pipeline профиля {profile_id}")
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "остановить", subject="настройки шага")
        raise ProfileStorageError("не удалось остановить шаг") from ex
    try:
        updated = pause(
            connection,
            profile_id,
            step,
            reason,
            config=config,
            now=moment,
        )
        state = get_state(connection, profile_id, step)
    except DatabaseError as ex:
        log_storage_failure(ex, "остановить", subject="настройки шага")
        raise ProfileStorageError("не удалось остановить шаг") from ex
    finally:
        connection.close()
    return _view(updated, state)


def set_mode(
    connection: Connection,
    profile_id: str,
    step: StepName,
    mode: StepMode,
    *,
    config: GeneratorConfig,
    now: datetime,
    target: int | None = None,
) -> StepSettings:
    """Switch the mode of one profile and step and keep its other settings.

    The current row is read first and every other field is written back,
    because ``upsert_settings`` replaces the whole row. A uniq step may enter
    ``auto`` only with an effective positive target: without it the scheduler
    has nothing to refill, and a paid render must never start without a goal.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Production step whose mode changes.
        mode: New mode.
        config: Global generator goal and threshold for a missing row.
        now: Moment of the change.
        target: New goal; ``None`` keeps the stored one.

    Returns:
        The effective settings after the change.

    Raises:
        ProfileValidationError: The uniq step would enter ``auto`` with a zero
            target.
    """
    current = read_settings(connection, profile_id, step, config)
    updated = replace(
        current,
        mode=mode,
        target=current.target if target is None else target,
    )
    require_auto_target(step, updated)
    upsert_settings(connection, updated, now.isoformat())
    connection.commit()
    return updated


def require_auto_target(step: StepName, settings: StepSettings) -> None:
    """Reject the automatic mode of a uniq step without a positive target."""
    if step is StepName.UNIQ and settings.mode is StepMode.AUTO and settings.target <= 0:
        raise ProfileValidationError("шаг uniq нельзя перевести в auto без цели больше нуля")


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
    updated = replace(current, mode=reset_mode(step))
    upsert_settings(connection, updated, now.isoformat())
    reset_state(connection, profile_id, step)
    connection.commit()
    return updated


def reset_mode(step: StepName) -> StepMode:
    """Return the mode a reset restores for one step."""
    return StepMode.MANUAL if step is StepName.UNIQ else StepMode.AUTO


__all__ = [
    "pause",
    "pause_step",
    "require_auto_target",
    "reset",
    "reset_mode",
    "set_mode",
]
