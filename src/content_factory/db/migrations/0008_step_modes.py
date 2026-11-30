"""Step settings and guard state of production profiles.

The migration creates ``step_settings`` and ``step_state`` and replaces
``profile_settings``. Every old row becomes the ``generation`` step of its
profile: ``refill_enabled = 1`` maps to ``auto``, everything else to
``manual``. A disabled goal (``NULL`` or zero) also zeroes its threshold, so
every migrated row satisfies the ``target = 0`` implies ``refill_at = 0``
invariant of the API. The old table is dropped only after the copy, and a
database that never had it passes through untouched.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0008"

_STEP_SETTINGS = """
CREATE TABLE IF NOT EXISTS step_settings (
    profile_id TEXT NOT NULL,
    step TEXT NOT NULL,
    mode TEXT NOT NULL,
    target INTEGER NOT NULL DEFAULT 0,
    refill_at INTEGER NOT NULL DEFAULT 0,
    photo_target INTEGER NOT NULL DEFAULT 0,
    photo_refill_at INTEGER NOT NULL DEFAULT 0,
    "limit" INTEGER NOT NULL DEFAULT 1,
    max_errors INTEGER NOT NULL DEFAULT 3,
    max_idle_ticks INTEGER NOT NULL DEFAULT 6,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, step)
)
"""

_STEP_STATE = """
CREATE TABLE IF NOT EXISTS step_state (
    profile_id TEXT NOT NULL,
    step TEXT NOT NULL,
    error_streak INTEGER NOT NULL DEFAULT 0,
    idle_ticks INTEGER NOT NULL DEFAULT 0,
    last_tick_at TEXT,
    last_success_at TEXT,
    last_progress_at TEXT,
    tripped_at TEXT,
    trip_reason TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, step)
)
"""

_COPY = """
INSERT INTO step_settings (
    profile_id, step, mode, target, refill_at, photo_target, photo_refill_at,
    "limit", max_errors, max_idle_ticks, updated_at
)
SELECT profile_id, 'generation',
       CASE WHEN refill_enabled = 1 THEN 'auto' ELSE 'manual' END,
       COALESCE(target, 0),
       CASE WHEN COALESCE(target, 0) = 0 THEN 0 ELSE COALESCE(refill_at, 0) END,
       {photo_target},
       CASE WHEN {photo_target} = 0 THEN 0 ELSE {photo_refill_at} END,
       1, 3, 6, updated_at
FROM profile_settings
WHERE TRUE
ON CONFLICT(profile_id, step) DO NOTHING
"""


def apply(connection: Connection) -> None:
    """Create the step tables and move the old profile settings into them.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_STEP_SETTINGS)
    connection.execute(_STEP_STATE)
    if not connection.has_table("profile_settings"):
        return
    columns = connection.columns("profile_settings")
    photo_target = "COALESCE(photo_target, 0)" if "photo_target" in columns else "0"
    photo_refill_at = "COALESCE(photo_refill_at, 0)" if "photo_refill_at" in columns else "0"
    connection.execute(_COPY.format(photo_target=photo_target, photo_refill_at=photo_refill_at))
    connection.execute("DROP TABLE profile_settings")


__all__ = ["VERSION", "apply"]
