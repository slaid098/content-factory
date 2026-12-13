"""Per-profile generation step settings: defaults, validation and storage."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.steps import get_settings as read_stored_settings
from content_factory.db.steps import upsert_settings
from content_factory.exceptions.errors import ProfileStorageError, ProfileValidationError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.profiles.api import ProfileUpdateRequest
from content_factory.schemas.profiles.registry import ProductionMethod, ProfileInfo
from content_factory.schemas.steps.settings import (
    StepName,
    StepSettings,
    default_settings,
)
from content_factory.utils.storage import log_storage_failure

_TARGET_MAX = 1000
_REFILL_MAX = 999


def settings_defaults(
    profile_id: str,
    global_config: GeneratorConfig,
    profile: ProfileInfo | None = None,
) -> StepSettings:
    """Return the default settings of the step that owns the profile goal."""
    step = _step(profile)
    return default_settings(profile_id, step, global_config)


def _step(profile: ProfileInfo | None) -> StepName:
    """Return the generation or uniq step of a profile."""
    if profile is not None and profile.method is ProductionMethod.UNIQUEIZATION:
        return StepName.UNIQ
    return StepName.GENERATION


def updated_settings(
    payload: ProfileUpdateRequest,
    current: StepSettings,
) -> StepSettings:
    """Merge a partial request with the stored settings and validate it."""
    mode = current.mode if payload.mode is None else payload.mode
    target = current.target if payload.target is None else payload.target
    refill_at = current.refill_at if payload.refill_at is None else payload.refill_at
    _validate_pair(target, refill_at)
    return StepSettings(
        profile_id=current.profile_id,
        step=current.step,
        mode=mode,
        target=target,
        refill_at=refill_at,
        limit=current.limit,
        max_errors=current.max_errors,
        max_idle_ticks=current.max_idle_ticks,
    )


def read_settings(
    data_dir: Path,
    profile_id: str,
    global_config: GeneratorConfig,
    profile: ProfileInfo | None = None,
) -> StepSettings:
    """Read the stored generation or uniq step settings of one profile."""
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "прочитать", subject="настройки профиля", profile_id=profile_id)
        raise ProfileStorageError("не удалось прочитать настройки профиля") from ex
    try:
        return read_stored_settings(connection, profile_id, _step(profile), global_config)
    except DatabaseError as ex:
        log_storage_failure(ex, "прочитать", subject="настройки профиля", profile_id=profile_id)
        raise ProfileStorageError("не удалось прочитать настройки профиля") from ex
    finally:
        connection.close()


def write_settings(
    data_dir: Path,
    settings: StepSettings,
    moment: datetime,
) -> None:
    """Persist the method step settings of one profile."""
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(
            ex,
            "сохранить",
            subject="настройки профиля",
            profile_id=settings.profile_id,
        )
        raise ProfileStorageError("не удалось сохранить настройки профиля") from ex
    try:
        upsert_settings(connection, settings, moment.isoformat())
        connection.commit()
    except DatabaseError as ex:
        log_storage_failure(
            ex,
            "сохранить",
            subject="настройки профиля",
            profile_id=settings.profile_id,
        )
        raise ProfileStorageError("не удалось сохранить настройки профиля") from ex
    finally:
        connection.close()


def _validate_pair(target: int, refill_at: int) -> None:
    """Validate one goal and threshold pair.

    Raises:
        ProfileValidationError: A value is out of range, a zero goal has a
            non-zero threshold, or a non-zero threshold is not below the goal.
    """
    if not 0 <= target <= _TARGET_MAX:
        raise ProfileValidationError(f"target должен быть в диапазоне 0..{_TARGET_MAX}: {target}")
    if not 0 <= refill_at <= _REFILL_MAX:
        raise ProfileValidationError(
            f"refill_at должен быть в диапазоне 0..{_REFILL_MAX}: {refill_at}"
        )
    if target == 0:
        if refill_at != 0:
            raise ProfileValidationError(f"при target=0 refill_at должен быть 0: {refill_at}")
        return
    if refill_at >= target:
        raise ProfileValidationError(
            f"refill_at должен быть меньше target: {refill_at} >= {target}"
        )


__all__ = [
    "read_settings",
    "settings_defaults",
    "updated_settings",
    "write_settings",
]
