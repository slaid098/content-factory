"""Access to step settings and guard state of production profiles.

Every operation is one SQL statement with ``?`` placeholders, so SQLite and
PostgreSQL share the same code. A missing settings row means project defaults
built from the global generator goal; a missing state row means zero counters.
"""

from __future__ import annotations

from collections.abc import Iterable

from content_factory.db.connection import Connection
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.steps.settings import (
    EMPTY_STATE,
    StepMode,
    StepName,
    StepSettings,
    StepState,
    default_settings,
)

_SELECT_SETTINGS = """
SELECT mode, target, refill_at, photo_target, photo_refill_at, "limit",
       max_errors, max_idle_ticks
FROM step_settings
WHERE profile_id = ? AND step = ?
"""

_SELECT_STEP_SETTINGS = """
SELECT profile_id, mode, target, refill_at, photo_target, photo_refill_at, "limit",
       max_errors, max_idle_ticks
FROM step_settings
WHERE step = ?
"""

_UPSERT_SETTINGS = """
INSERT INTO step_settings (
    profile_id, step, mode, target, refill_at, photo_target, photo_refill_at,
    "limit", max_errors, max_idle_ticks, updated_at
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(profile_id, step) DO UPDATE SET
    mode = excluded.mode,
    target = excluded.target,
    refill_at = excluded.refill_at,
    photo_target = excluded.photo_target,
    photo_refill_at = excluded.photo_refill_at,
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


def get_settings(
    connection: Connection,
    profile_id: str,
    step: StepName,
    config: GeneratorConfig,
) -> StepSettings:
    """Read the settings of one profile and step.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Production step the settings belong to.
        config: Global generator goal and threshold used without a row.

    Returns:
        Stored settings or :func:`default_settings` when the row is missing.
    """
    row = connection.execute(_SELECT_SETTINGS, (profile_id, step.value)).fetchone()
    if row is None:
        return default_settings(profile_id, step, config)
    return StepSettings(
        profile_id=profile_id,
        step=step,
        mode=StepMode(row[0]),
        target=int(row[1]),
        refill_at=int(row[2]),
        photo_target=int(row[3]),
        photo_refill_at=int(row[4]),
        limit=int(row[5]),
        max_errors=int(row[6]),
        max_idle_ticks=int(row[7]),
    )


def list_settings(
    connection: Connection,
    profile_ids: Iterable[str],
    step: StepName,
    config: GeneratorConfig,
) -> dict[str, StepSettings]:
    """Read the settings of many profiles at once.

    Args:
        connection: Open connection to the operational database.
        profile_ids: Profiles to return; defaults fill the missing rows.
        step: Production step the settings belong to.
        config: Global generator goal and threshold used without a row.

    Returns:
        Settings keyed by profile id in the order of ``profile_ids``.
    """
    rows = connection.execute(_SELECT_STEP_SETTINGS, (step.value,)).fetchall()
    stored = {
        str(row[0]): StepSettings(
            profile_id=str(row[0]),
            step=step,
            mode=StepMode(row[1]),
            target=int(row[2]),
            refill_at=int(row[3]),
            photo_target=int(row[4]),
            photo_refill_at=int(row[5]),
            limit=int(row[6]),
            max_errors=int(row[7]),
            max_idle_ticks=int(row[8]),
        )
        for row in rows
    }
    return {
        profile_id: stored.get(profile_id) or default_settings(profile_id, step, config)
        for profile_id in profile_ids
    }


def upsert_settings(connection: Connection, settings: StepSettings, now: str) -> None:
    """Insert or replace the settings of one profile and step.

    Args:
        connection: Open connection to the operational database.
        settings: New settings of the pair.
        now: ISO 8601 moment of the change.
    """
    connection.execute(
        _UPSERT_SETTINGS,
        (
            settings.profile_id,
            settings.step.value,
            settings.mode.value,
            settings.target,
            settings.refill_at,
            settings.photo_target,
            settings.photo_refill_at,
            settings.limit,
            settings.max_errors,
            settings.max_idle_ticks,
            now,
        ),
    )


def get_state(connection: Connection, profile_id: str, step: StepName) -> StepState:
    """Read the guard counters of one profile and step.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Production step the state belongs to.

    Returns:
        Stored counters or zero counters when the row is missing.
    """
    row = connection.execute(_SELECT_STATE, (profile_id, step.value)).fetchone()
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
    step: StepName,
    state: StepState,
    now: str,
) -> None:
    """Insert or replace the guard counters of one profile and step.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Production step the state belongs to.
        state: New counters and trip fields.
        now: ISO 8601 moment of the change.
    """
    connection.execute(
        _UPSERT_STATE,
        (
            profile_id,
            step.value,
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


def reset_state(connection: Connection, profile_id: str, step: StepName) -> None:
    """Drop the counters of one profile and step.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_2``.
        step: Production step whose counters are cleared.
    """
    connection.execute(_DELETE_STATE, (profile_id, step.value))


__all__ = [
    "get_settings",
    "get_state",
    "list_settings",
    "reset_state",
    "upsert_settings",
    "upsert_state",
]
