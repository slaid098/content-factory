"""Step settings and guard state in the operational database."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from importlib import import_module
from pathlib import Path

import pytest

from content_factory.db.connection import connect
from content_factory.db.steps import (
    get_photo_goal,
    get_settings,
    get_state,
    list_settings,
    move_photo_goal,
    reset_state,
    upsert_settings,
    upsert_state,
)
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.database.port import Connection
from content_factory.schemas.steps.settings import (
    EMPTY_STATE,
    PhotoGoal,
    StepMode,
    StepName,
    StepSettings,
    StepState,
)

_NOW = "2026-11-24T12:00:00+00:00"
_CONFIG = GeneratorConfig(target=20, refill_at=2)
_LEGACY_VERSIONS = ("0001", "0002", "0003", "0004", "0005", "0006", "0007")


def _settings(
    profile_id: str = "dating/profile_2",
    *,
    mode: StepMode = StepMode.AUTO,
) -> StepSettings:
    return StepSettings(
        profile_id=profile_id,
        step=StepName.GENERATION,
        mode=mode,
        target=30,
        refill_at=5,
        limit=2,
        max_errors=7,
        max_idle_ticks=9,
    )


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[Connection]:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    yield connection
    connection.close()


def test_missing_settings_row_uses_project_defaults(connection: Connection) -> None:
    stored = get_settings(connection, "dating/profile_2", StepName.GENERATION, _CONFIG)

    assert stored == StepSettings(
        profile_id="dating/profile_2",
        step=StepName.GENERATION,
        mode=StepMode.MANUAL,
        target=20,
        refill_at=2,
        limit=1,
        max_errors=3,
        max_idle_ticks=6,
    )


def test_upsert_stores_all_settings(connection: Connection) -> None:
    upsert_settings(connection, _settings(), _NOW)

    assert get_settings(connection, "dating/profile_2", StepName.GENERATION, _CONFIG) == _settings()


def test_second_upsert_replaces_the_row(connection: Connection) -> None:
    upsert_settings(connection, _settings(), _NOW)
    upsert_settings(connection, _settings(mode=StepMode.MANUAL), _NOW)

    assert (
        get_settings(connection, "dating/profile_2", StepName.GENERATION, _CONFIG).mode
        is StepMode.MANUAL
    )
    rows = connection.execute("SELECT COUNT(*) FROM step_settings").fetchone()
    assert rows[0] == 1


def test_updated_at_is_written(connection: Connection) -> None:
    upsert_settings(connection, _settings(), _NOW)

    row = connection.execute(
        "SELECT updated_at FROM step_settings WHERE profile_id = ? AND step = ?",
        ("dating/profile_2", "generation"),
    ).fetchone()
    assert row[0] == _NOW


def test_list_settings_fills_missing_rows(connection: Connection) -> None:
    upsert_settings(connection, _settings(), _NOW)

    stored = list_settings(
        connection,
        ("dating/profile_1", "dating/profile_2"),
        StepName.GENERATION,
        _CONFIG,
    )

    assert list(stored) == ["dating/profile_1", "dating/profile_2"]
    assert stored["dating/profile_2"] == _settings()
    assert stored["dating/profile_1"].mode is StepMode.MANUAL
    assert stored["dating/profile_1"].target == 20


def test_missing_state_row_is_empty(connection: Connection) -> None:
    assert get_state(connection, "dating/profile_2", StepName.GENERATION) == EMPTY_STATE


def test_state_round_trips(connection: Connection) -> None:
    state = StepState(2, 3, _NOW, None, _NOW, None, None)

    upsert_state(connection, "dating/profile_2", StepName.GENERATION, state, _NOW)

    assert get_state(connection, "dating/profile_2", StepName.GENERATION) == state


def test_reset_state_drops_the_row(connection: Connection) -> None:
    state = StepState(2, 3, _NOW, None, _NOW, _NOW, "ошибок подряд: 3 (порог 3)")
    upsert_state(connection, "dating/profile_2", StepName.GENERATION, state, _NOW)

    reset_state(connection, "dating/profile_2", StepName.GENERATION)

    assert get_state(connection, "dating/profile_2", StepName.GENERATION) == EMPTY_STATE


def test_migration_creates_the_step_tables(connection: Connection) -> None:
    assert connection.has_table("step_settings") is True
    assert connection.has_table("step_state") is True
    assert connection.has_table("profile_settings") is False
    assert "0008" in {
        str(row[0])
        for row in connection.execute("SELECT version FROM schema_migrations").fetchall()
    }


def test_step_migration_is_idempotent(connection: Connection) -> None:
    migration = import_module("content_factory.db.migrations.0008_step_modes")

    migration.apply(connection)
    migration.apply(connection)
    connection.commit()

    assert connection.has_table("step_settings") is True
    assert connection.has_table("step_state") is True


def test_migration_moves_legacy_profile_settings(tmp_path: Path) -> None:
    path = tmp_path / "db" / "db.sqlite3"
    path.parent.mkdir(parents=True)
    legacy = sqlite3.connect(path)
    try:
        legacy.execute(
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        legacy.executemany(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            [(version, _NOW) for version in _LEGACY_VERSIONS],
        )
        legacy.execute(
            """
            CREATE TABLE profile_settings (
                profile_id TEXT PRIMARY KEY,
                refill_enabled INTEGER NOT NULL DEFAULT 0,
                target INTEGER,
                refill_at INTEGER,
                photo_target INTEGER,
                photo_refill_at INTEGER,
                updated_at TEXT NOT NULL
            )
            """
        )
        legacy.executemany(
            "INSERT INTO profile_settings VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("dating/profile_1", 1, 5, 1, 10, 4, _NOW),
                ("dating/profile_2", 0, 7, 2, None, None, _NOW),
                ("dating/profile_3", 1, None, None, 0, 0, _NOW),
                ("dating/profile_4", 0, None, 3, 0, 0, _NOW),
                ("dating/profile_5", 1, 0, 4, 0, 0, _NOW),
            ],
        )
        legacy.commit()
    finally:
        legacy.close()

    connection = connect(path)
    try:
        assert connection.has_table("profile_settings") is False
        first = get_settings(connection, "dating/profile_1", StepName.GENERATION, _CONFIG)
        second = get_settings(connection, "dating/profile_2", StepName.GENERATION, _CONFIG)
        third = get_settings(connection, "dating/profile_3", StepName.GENERATION, _CONFIG)
        fourth = get_settings(connection, "dating/profile_4", StepName.GENERATION, _CONFIG)
        fifth = get_settings(connection, "dating/profile_5", StepName.GENERATION, _CONFIG)
        assert first.mode is StepMode.AUTO
        assert (first.target, first.refill_at) == (5, 1)
        assert second.mode is StepMode.MANUAL
        assert (second.target, second.refill_at) == (7, 2)
        assert third.mode is StepMode.AUTO
        assert (third.target, third.refill_at) == (0, 0)
        assert fourth.mode is StepMode.MANUAL
        assert (fourth.target, fourth.refill_at) == (0, 0)
        assert fifth.mode is StepMode.AUTO
        assert (fifth.target, fifth.refill_at) == (0, 0)
    finally:
        connection.close()


def test_new_settings_do_not_write_photo_columns(connection: Connection) -> None:
    upsert_settings(connection, _settings(), _NOW)

    row = connection.execute(
        """
        SELECT photo_target, photo_refill_at FROM step_settings
        WHERE profile_id = ? AND step = ?
        """,
        ("dating/profile_2", "generation"),
    ).fetchone()

    assert (row[0], row[1]) == (0, 0)


def test_move_photo_goal_writes_target_and_resets_state(connection: Connection) -> None:
    connection.execute(
        """
        INSERT INTO step_settings (
            profile_id, step, mode, target, refill_at, photo_target,
            photo_refill_at, "limit", max_errors, max_idle_ticks, updated_at
        ) VALUES ('dating/profile_1', 'generation', 'auto', 30, 5, 12, 3, 2, 3, 6, ?)
        """,
        (_NOW,),
    )
    upsert_state(
        connection,
        "dating/profile_1_posts",
        StepName.GENERATION,
        StepState(2, 1, _NOW, None, _NOW, None, None),
        _NOW,
    )

    assert get_photo_goal(connection, "dating/profile_1") == PhotoGoal(12, 3)
    assert move_photo_goal(connection, "dating/profile_1", "dating/profile_1_posts", _NOW)
    posts = get_settings(connection, "dating/profile_1_posts", StepName.GENERATION, _CONFIG)
    assert (posts.mode, posts.target, posts.refill_at) == (StepMode.MANUAL, 12, 3)
    assert get_photo_goal(connection, "dating/profile_1") == PhotoGoal(0, 0)
    assert get_state(connection, "dating/profile_1_posts", StepName.GENERATION) == EMPTY_STATE
    assert not move_photo_goal(connection, "dating/profile_1", "dating/profile_1_posts", _NOW)
