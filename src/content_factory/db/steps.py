"""Access to step settings and guard state of production profiles.

Every operation is one SQL statement with ``?`` placeholders, so SQLite and
PostgreSQL share the same code. A missing settings row means project defaults
built from the global generator goal; the uniq step has its own zero goal.
A missing state row means zero counters.
"""

from __future__ import annotations

from collections.abc import Iterable

from content_factory.db.connection import Connection
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import WorkType
from content_factory.schemas.steps.settings import (
    DEFAULT_LIMIT,
    DEFAULT_MAX_ERRORS,
    DEFAULT_MAX_IDLE_TICKS,
    EMPTY_STATE,
    PhotoGoal,
    StepMode,
    StepName,
    StepSettings,
    StepState,
    default_settings,
    normalize_step,
    require_step_id,
)

_SELECT_SETTINGS = """
SELECT mode, target, refill_at, "limit", max_errors, max_idle_ticks
FROM step_settings
WHERE profile_id = ? AND step = ?
"""

_SELECT_STEP_SETTINGS = """
SELECT profile_id, mode, target, refill_at, "limit", max_errors, max_idle_ticks
FROM step_settings
WHERE step = ?
"""

_UPSERT_SETTINGS = """
INSERT INTO step_settings (
    profile_id, step, mode, target, refill_at, "limit", max_errors,
    max_idle_ticks, updated_at
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(profile_id, step) DO UPDATE SET
    mode = excluded.mode,
    target = excluded.target,
    refill_at = excluded.refill_at,
    "limit" = excluded."limit",
    max_errors = excluded.max_errors,
    max_idle_ticks = excluded.max_idle_ticks,
    updated_at = excluded.updated_at
"""

_SELECT_STATE = """
SELECT error_streak, idle_ticks, last_tick_at, last_success_at, last_progress_at,
       tripped_at, trip_reason
FROM step_state
WHERE profile_id = ? AND step = ?
"""

_UPSERT_STATE = """
INSERT INTO step_state (
    profile_id, step, error_streak, idle_ticks, last_tick_at, last_success_at,
    last_progress_at, tripped_at, trip_reason, updated_at
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(profile_id, step) DO UPDATE SET
    error_streak = excluded.error_streak,
    idle_ticks = excluded.idle_ticks,
    last_tick_at = excluded.last_tick_at,
    last_success_at = excluded.last_success_at,
    last_progress_at = excluded.last_progress_at,
    tripped_at = excluded.tripped_at,
    trip_reason = excluded.trip_reason,
    updated_at = excluded.updated_at
"""

_DELETE_STATE = "DELETE FROM step_state WHERE profile_id = ? AND step = ?"
_DELETE_PROFILE_STATE = "DELETE FROM step_state WHERE profile_id = ?"

_SELECT_PHOTO_GOAL = """
SELECT photo_target, photo_refill_at
FROM step_settings
WHERE profile_id = ? AND step = 'generation'
"""

_SELECT_SETTINGS_ROW = """
SELECT 1 FROM step_settings
WHERE profile_id = ? AND step = 'generation'
"""

_INSERT_MOVED_GOAL = """
INSERT INTO step_settings (
    profile_id, step, mode, target, refill_at, "limit", max_errors,
    max_idle_ticks, updated_at
)
VALUES (?, 'generation', ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(profile_id, step) DO NOTHING
"""

_CLEAR_PHOTO_GOAL = """
UPDATE step_settings
SET photo_target = 0, photo_refill_at = 0
WHERE profile_id = ? AND step = 'generation'
"""


def get_settings(
    connection: Connection,
    profile_id: str,
    step: str | StepName,
    config: GeneratorConfig,
    work_type: WorkType | str | None = None,
) -> StepSettings:
    """Read the settings of one profile and step.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Legacy production step or dynamic recipe step id.
        config: Global generator goal and threshold used without a row.
        work_type: Cube work type used for the default of a recipe step.

    Returns:
        Stored settings or :func:`default_settings` when the row is missing.

    Raises:
        ValueError: The step id is empty, unsafe or too long.
    """
    step_id = require_step_id(step)
    normalized: str | StepName = step_id if work_type is not None else normalize_step(step)
    row = connection.execute(_SELECT_SETTINGS, (profile_id, step_id)).fetchone()
    if row is None:
        return default_settings(profile_id, normalized, config, work_type)
    return StepSettings(
        profile_id=profile_id,
        step=normalized,
        mode=StepMode(row[0]),
        target=int(row[1]),
        refill_at=int(row[2]),
        limit=int(row[3]),
        max_errors=int(row[4]),
        max_idle_ticks=int(row[5]),
    )


def get_stored_settings(
    connection: Connection,
    profile_id: str,
    step: str | StepName,
    *,
    work_type: WorkType | str | None = None,
) -> StepSettings | None:
    """Read the stored settings row of a pair without applying defaults.

    Returns ``None`` when the row does not exist, so callers such as the
    recipe refill can distinguish an unconfigured goal from a stored zero.
    """
    step_id = require_step_id(step)
    normalized: str | StepName = step_id if work_type is not None else normalize_step(step)
    row = connection.execute(_SELECT_SETTINGS, (profile_id, step_id)).fetchone()
    if row is None:
        return None
    return StepSettings(
        profile_id=profile_id,
        step=normalized,
        mode=StepMode(row[0]),
        target=int(row[1]),
        refill_at=int(row[2]),
        limit=int(row[3]),
        max_errors=int(row[4]),
        max_idle_ticks=int(row[5]),
    )


def list_settings(
    connection: Connection,
    profile_ids: Iterable[str],
    step: str | StepName,
    config: GeneratorConfig,
    work_type: WorkType | str | None = None,
) -> dict[str, StepSettings]:
    """Read the settings of many profiles at once.

    Args:
        connection: Open connection to the operational database.
        profile_ids: Profiles to return; defaults fill the missing rows.
        step: Legacy production step or dynamic recipe step id.
        config: Global generator goal and threshold used without a row.
        work_type: Cube work type used for the default of a recipe step.

    Returns:
        Settings keyed by profile id in the order of ``profile_ids``.

    Raises:
        ValueError: The step id is empty, unsafe or too long.
    """
    step_id = require_step_id(step)
    normalized: str | StepName = step_id if work_type is not None else normalize_step(step)
    rows = connection.execute(_SELECT_STEP_SETTINGS, (step_id,)).fetchall()
    stored = {
        str(row[0]): StepSettings(
            profile_id=str(row[0]),
            step=normalized,
            mode=StepMode(row[1]),
            target=int(row[2]),
            refill_at=int(row[3]),
            limit=int(row[4]),
            max_errors=int(row[5]),
            max_idle_ticks=int(row[6]),
        )
        for row in rows
    }
    return {
        profile_id: stored.get(profile_id)
        or default_settings(profile_id, normalized, config, work_type)
        for profile_id in profile_ids
    }


def upsert_settings(connection: Connection, settings: StepSettings, now: str) -> None:
    """Insert or replace the settings of one profile and step.

    Args:
        connection: Open connection to the operational database.
        settings: New settings of the pair.
        now: ISO 8601 moment of the change.
    """
    step_id = require_step_id(settings.step)
    connection.execute(
        _UPSERT_SETTINGS,
        (
            settings.profile_id,
            step_id,
            settings.mode.value,
            settings.target,
            settings.refill_at,
            settings.limit,
            settings.max_errors,
            settings.max_idle_ticks,
            now,
        ),
    )


def get_photo_goal(connection: Connection, profile_id: str) -> PhotoGoal | None:
    """Return the legacy photo goal of a combined profile.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_1``.

    Returns:
        Stored ``photo_target`` and ``photo_refill_at`` of the generation
        step, or ``None`` when the profile has no generation row. A stored
        zero is a real value: it disables the photo goal.
    """
    row = connection.execute(_SELECT_PHOTO_GOAL, (profile_id,)).fetchone()
    if row is None:
        return None
    return PhotoGoal(target=int(row[0]), refill_at=int(row[1]))


def move_photo_goal(
    connection: Connection,
    source_profile_id: str,
    target_profile_id: str,
    now: str,
) -> bool:
    """Move the photo goal of a combined profile to its posts profile.

    The legacy ``photo_target`` and ``photo_refill_at`` columns of the source
    generation row become the regular ``target`` and ``refill_at`` of the new
    posts profile. The new row starts in ``manual`` mode with the default
    guard limits: a split creates a profile, it does not start its paid work.
    A repeated call is a no-op: an existing target row is never replaced and
    state is dropped only together with a moved goal.

    Args:
        connection: Open connection to the operational database.
        source_profile_id: Old combined profile that holds the photo goal.
        target_profile_id: New posts profile that receives it.
        now: ISO 8601 moment of the move.

    Returns:
        ``True`` when a target settings row was inserted.
    """
    if connection.execute(_SELECT_SETTINGS_ROW, (target_profile_id,)).fetchone() is not None:
        return False
    goal = get_photo_goal(connection, source_profile_id)
    if goal is None:
        return False
    refill_at = goal.refill_at if goal.target > 0 else 0
    connection.execute(
        _INSERT_MOVED_GOAL,
        (
            target_profile_id,
            StepMode.MANUAL.value,
            goal.target,
            refill_at,
            DEFAULT_LIMIT,
            DEFAULT_MAX_ERRORS,
            DEFAULT_MAX_IDLE_TICKS,
            now,
        ),
    )
    connection.execute(_DELETE_PROFILE_STATE, (target_profile_id,))
    connection.execute(_CLEAR_PHOTO_GOAL, (source_profile_id,))
    return True


def get_state(connection: Connection, profile_id: str, step: str | StepName) -> StepState:
    """Read the guard counters of one profile and step.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Legacy step or dynamic recipe step id.

    Returns:
        Stored counters or zero counters when the row is missing.

    Raises:
        ValueError: The step id is empty, unsafe or too long.
    """
    step_id = require_step_id(step)
    row = connection.execute(_SELECT_STATE, (profile_id, step_id)).fetchone()
    if row is None:
        return EMPTY_STATE
    return StepState(
        error_streak=int(row[0]),
        idle_ticks=int(row[1]),
        last_tick_at=None if row[2] is None else str(row[2]),
        last_success_at=None if row[3] is None else str(row[3]),
        last_progress_at=None if row[4] is None else str(row[4]),
        tripped_at=None if row[5] is None else str(row[5]),
        trip_reason=None if row[6] is None else str(row[6]),
    )


def upsert_state(
    connection: Connection,
    profile_id: str,
    step: str | StepName,
    state: StepState,
    now: str,
) -> None:
    """Insert or replace the guard counters of one profile and step.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Legacy step or dynamic recipe step id.
        state: New counters and trip fields.
        now: ISO 8601 moment of the change.

    Raises:
        ValueError: The step id is empty, unsafe or too long.
    """
    step_id = require_step_id(step)
    connection.execute(
        _UPSERT_STATE,
        (
            profile_id,
            step_id,
            state.error_streak,
            state.idle_ticks,
            state.last_tick_at,
            state.last_success_at,
            state.last_progress_at,
            state.tripped_at,
            state.trip_reason,
            now,
        ),
    )


def reset_state(connection: Connection, profile_id: str, step: str | StepName) -> None:
    """Drop the counters of one profile and step.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Legacy step or dynamic recipe step id whose counters are cleared.

    Raises:
        ValueError: The step id is empty, unsafe or too long.
    """
    step_id = require_step_id(step)
    connection.execute(_DELETE_STATE, (profile_id, step_id))


__all__ = [
    "get_photo_goal",
    "get_settings",
    "get_state",
    "get_stored_settings",
    "list_settings",
    "move_photo_goal",
    "reset_state",
    "upsert_settings",
    "upsert_state",
]
