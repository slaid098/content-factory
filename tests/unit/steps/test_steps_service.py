"""Tick service: counters, guard trips, alerts and mode changes."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.unit.common.profile_helpers import (
    add_profile,
    make_programmatic_profile,
    make_uniq_profile,
    set_profile_step,
)

from content_factory.db import steps as step_store
from content_factory.db.connection import connect
from content_factory.db.errors import OperationalError
from content_factory.db.steps import get_settings, get_state, upsert_settings, upsert_state
from content_factory.exceptions.errors import (
    ConfigError,
    ProfileStorageError,
)
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.database.port import Connection
from content_factory.schemas.notify.alert import AlertKind
from content_factory.schemas.steps.settings import (
    EMPTY_STATE,
    StepMode,
    StepName,
    StepSettings,
    StepState,
    TickOutcome,
)
from content_factory.services.steps import service

steps_modes = import_module("content_factory.services.steps.modes")

_NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
_CONFIG = GeneratorConfig(target=20, refill_at=2)
_SETTINGS = StepSettings(
    profile_id="dating/profile_2",
    step=StepName.GENERATION,
    mode=StepMode.AUTO,
    target=20,
    refill_at=2,
    limit=1,
    max_errors=3,
    max_idle_ticks=6,
)


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[Connection]:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    yield connection
    connection.close()


def _persist_step(
    data_dir: Path,
    profile_id: str,
    step: str | StepName,
    mode: StepMode,
) -> None:
    """Persist one step settings row outside the service under test."""
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        upsert_settings(
            connection,
            replace(_SETTINGS, profile_id=profile_id, step=step, mode=mode),
            _NOW.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()


@pytest.fixture
def _quiet_alerts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, datetime]]:
    """Keep the guard away from the real Telegram and record its alerts."""
    sent: list[tuple[str, datetime]] = []

    def _send(_connection: Connection, text: str, now: datetime) -> datetime:
        sent.append((text, now))
        return now

    monkeypatch.setattr(service, "_send_trip_alert", _send)
    monkeypatch.setattr(service, "save_alert_time", lambda *_args, **_kwargs: None)
    return sent


def test_success_resets_counters_and_marks_success(connection: Connection) -> None:
    upsert_state(
        connection,
        "dating/profile_2",
        StepName.GENERATION,
        StepState(2, 5, None, None, None, None, None),
        _NOW.isoformat(),
    )

    verdict = service.record_tick(connection, _SETTINGS, TickOutcome.SUCCESS, now=_NOW)

    state = get_state(connection, "dating/profile_2", StepName.GENERATION)
    assert verdict.reason is None
    assert state.error_streak == 0
    assert state.idle_ticks == 0
    assert state.last_success_at == _NOW.isoformat()
    assert state.last_progress_at == _NOW.isoformat()


def test_progress_resets_counters_without_marking_success(connection: Connection) -> None:
    upsert_state(
        connection,
        "dating/profile_2",
        StepName.GENERATION,
        StepState(2, 5, None, None, None, None, None),
        _NOW.isoformat(),
    )

    service.record_tick(connection, _SETTINGS, TickOutcome.PROGRESS, now=_NOW)

    state = get_state(connection, "dating/profile_2", StepName.GENERATION)
    assert state.error_streak == 0
    assert state.idle_ticks == 0
    assert state.last_success_at is None
    assert state.last_progress_at == _NOW.isoformat()


@pytest.mark.parametrize("outcome", [TickOutcome.SKIPPED, TickOutcome.NEUTRAL])
def test_skipped_and_neutral_only_move_the_tick_time(
    connection: Connection,
    outcome: TickOutcome,
) -> None:
    upsert_state(
        connection,
        "dating/profile_2",
        StepName.GENERATION,
        StepState(2, 5, None, None, None, None, None),
        _NOW.isoformat(),
    )

    service.record_tick(connection, _SETTINGS, outcome, now=_NOW)

    state = get_state(connection, "dating/profile_2", StepName.GENERATION)
    assert state.error_streak == 2
    assert state.idle_ticks == 5
    assert state.last_tick_at == _NOW.isoformat()


def test_idle_ticks_trip_after_the_limit(
    connection: Connection,
    _quiet_alerts: list[tuple[str, datetime]],
) -> None:
    for _ in range(5):
        assert service.record_tick(connection, _SETTINGS, TickOutcome.IDLE, now=_NOW).reason is None

    verdict = service.record_tick(connection, _SETTINGS, TickOutcome.IDLE, now=_NOW)

    state = get_state(connection, "dating/profile_2", StepName.GENERATION)
    stored = get_settings(connection, "dating/profile_2", StepName.GENERATION, _CONFIG)
    assert verdict.reason is not None
    assert state.idle_ticks == 6
    assert state.tripped_at == _NOW.isoformat()
    assert state.trip_reason == verdict.reason
    assert stored.mode is StepMode.MANUAL


def test_errors_trip_after_the_limit(
    connection: Connection,
    _quiet_alerts: list[tuple[str, datetime]],
) -> None:
    service.record_tick(connection, _SETTINGS, TickOutcome.FAILED, now=_NOW, error="boom")
    service.record_tick(connection, _SETTINGS, TickOutcome.FAILED, now=_NOW, error="boom")

    verdict = service.record_tick(connection, _SETTINGS, TickOutcome.FAILED, now=_NOW, error="boom")

    state = get_state(connection, "dating/profile_2", StepName.GENERATION)
    assert verdict.reason is not None
    assert state.error_streak == 3
    assert state.trip_reason == verdict.reason


def test_failed_tick_logs_its_error(
    connection: Connection,
    log_records: list[dict[str, Any]],
) -> None:
    service.record_tick(
        connection,
        _SETTINGS,
        TickOutcome.FAILED,
        now=_NOW,
        error="prefect down",
    )

    assert any(
        record["level"].name == "WARNING" and "prefect down" in record["message"]
        for record in log_records
    )


def test_trip_sends_one_alert_and_logs_the_reason(
    connection: Connection,
    _quiet_alerts: list[tuple[str, datetime]],
    log_records: list[dict[str, Any]],
) -> None:
    for _ in range(3):
        service.record_tick(connection, _SETTINGS, TickOutcome.FAILED, now=_NOW, error="boom")

    assert len(_quiet_alerts) == 1
    text, moment = _quiet_alerts[0]
    assert "dating/profile_2" in text
    assert "generation" in text
    assert moment == _NOW
    assert any(
        record["level"].name == "WARNING" and "остановлен" in record["message"]
        for record in log_records
    )


def test_alert_failure_does_not_raise(
    connection: Connection,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
    _quiet_alerts: list[tuple[str, datetime]],
) -> None:
    def _fail(*_args: object, **_kwargs: object) -> datetime:
        raise OSError("telegram is down")

    monkeypatch.setattr(service, "_send_trip_alert", _fail)

    for _ in range(2):
        service.record_tick(connection, _SETTINGS, TickOutcome.FAILED, now=_NOW, error="boom")
    verdict = service.record_tick(connection, _SETTINGS, TickOutcome.FAILED, now=_NOW, error="boom")

    assert verdict.reason is not None
    assert any(
        record["level"].name == "WARNING" and "алерт" in record["message"] for record in log_records
    )


def test_alert_time_failure_does_not_raise(
    connection: Connection,
    monkeypatch: pytest.MonkeyPatch,
    _quiet_alerts: list[tuple[str, datetime]],
) -> None:
    def _fail(*_args: object, **_kwargs: object) -> None:
        raise OperationalError("schema is locked")

    monkeypatch.setattr(service, "save_alert_time", _fail)

    for _ in range(2):
        service.record_tick(connection, _SETTINGS, TickOutcome.FAILED, now=_NOW, error="boom")
    verdict = service.record_tick(connection, _SETTINGS, TickOutcome.FAILED, now=_NOW, error="boom")

    assert verdict.reason is not None


def test_database_failure_is_logged_and_continues(
    connection: Connection,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    def _fail(*_args: object, **_kwargs: object) -> StepState:
        raise OperationalError("table is locked")

    monkeypatch.setattr(service, "get_state", _fail)

    verdict = service.record_tick(connection, _SETTINGS, TickOutcome.SUCCESS, now=_NOW)

    assert verdict.reason is None
    assert any(
        record["level"].name == "ERROR" and "записать исход" in record["message"]
        for record in log_records
    )


def test_set_mode_keeps_the_other_settings(connection: Connection) -> None:
    service.set_mode(
        connection,
        "dating/profile_2",
        StepName.GENERATION,
        StepMode.AUTO,
        config=_CONFIG,
        now=_NOW,
    )

    stored = get_settings(connection, "dating/profile_2", StepName.GENERATION, _CONFIG)
    assert stored.mode is StepMode.AUTO
    assert stored.target == 20
    assert stored.refill_at == 2


def test_reset_returns_auto_and_clears_state(connection: Connection) -> None:
    upsert_state(
        connection,
        "dating/profile_2",
        StepName.GENERATION,
        StepState(3, 6, _NOW.isoformat(), None, None, _NOW.isoformat(), "стоп"),
        _NOW.isoformat(),
    )

    stored = service.reset(
        connection,
        "dating/profile_2",
        StepName.GENERATION,
        config=_CONFIG,
        now=_NOW,
    )

    assert stored.mode is StepMode.AUTO
    assert get_state(connection, "dating/profile_2", StepName.GENERATION) == EMPTY_STATE


def test_reset_step_returns_the_reset_view(tmp_path: Path) -> None:
    add_profile(tmp_path, name="profile_2")
    set_profile_step(tmp_path, "dating/profile_2", target=5, refill_at=1)

    view = service.reset_step(
        tmp_path,
        "dating/profile_2",
        StepName.GENERATION,
        config=_CONFIG,
        now=_NOW,
    )

    assert view.mode is StepMode.AUTO
    assert view.target == 5
    assert view.error_streak == 0
    assert view.trip_reason is None


def test_update_profile_mode_switches_every_pipeline_step(tmp_path: Path) -> None:
    add_profile(tmp_path)

    views = service.update_profile_mode(
        tmp_path,
        "dating/profile_1",
        StepMode.AUTO,
        config=_CONFIG,
        now=_NOW,
    )

    assert [view.step for view in views] == ["vast", "clef", "mp4", "generation"]
    assert all(view.mode is StepMode.AUTO for view in views)
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        for step in ("vast", "clef", "mp4", "generation"):
            assert get_settings(connection, "dating/profile_1", step, _CONFIG).mode is StepMode.AUTO
    finally:
        connection.close()


def test_update_profile_mode_keeps_steps_outside_the_pipeline(tmp_path: Path) -> None:
    add_profile(tmp_path)
    _persist_step(tmp_path, "dating/profile_1", "uniq", StepMode.AUTO)

    service.update_profile_mode(
        tmp_path,
        "dating/profile_1",
        StepMode.MANUAL,
        config=_CONFIG,
        now=_NOW,
    )

    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        assert get_settings(connection, "dating/profile_1", "uniq", _CONFIG).mode is StepMode.AUTO
        assert (
            get_settings(connection, "dating/profile_1", StepName.GENERATION, _CONFIG).mode
            is StepMode.MANUAL
        )
        for step in ("vast", "clef", "mp4"):
            assert (
                get_settings(connection, "dating/profile_1", step, _CONFIG).mode is StepMode.MANUAL
            )
    finally:
        connection.close()


def test_update_profile_mode_rolls_back_a_failed_later_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(tmp_path)
    original = steps_modes.upsert_settings
    written: list[str] = []

    def failing(connection: Connection, settings: StepSettings, moment: str) -> None:
        written.append(settings.step)
        if len(written) == 2:
            raise OperationalError("disk is full")
        original(connection, settings, moment)

    monkeypatch.setattr(steps_modes, "upsert_settings", failing)

    with pytest.raises(ProfileStorageError):
        service.update_profile_mode(
            tmp_path,
            "dating/profile_1",
            StepMode.AUTO,
            config=_CONFIG,
            now=_NOW,
        )

    assert written == ["vast", "clef"]
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        assert (
            get_settings(connection, "dating/profile_1", "vast", _CONFIG, "generate").mode
            is StepMode.MANUAL
        )
        assert (
            get_settings(connection, "dating/profile_1", "clef", _CONFIG, "llm").mode
            is StepMode.AUTO
        )
        assert (
            get_settings(connection, "dating/profile_1", "mp4", _CONFIG, "local").mode
            is StepMode.AUTO
        )
    finally:
        connection.close()


def test_reset_profile_clears_every_pipeline_step(tmp_path: Path) -> None:
    add_profile(tmp_path)
    for step in ("vast", "clef", "mp4", StepName.GENERATION):
        _persist_step(tmp_path, "dating/profile_1", step, StepMode.MANUAL)
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        for step in ("vast", "clef", "mp4", StepName.GENERATION):
            upsert_state(
                connection,
                "dating/profile_1",
                step,
                StepState(3, 6, _NOW.isoformat(), None, None, _NOW.isoformat(), "стоп"),
                _NOW.isoformat(),
            )
        connection.commit()
    finally:
        connection.close()

    views = service.reset_profile(
        tmp_path,
        "dating/profile_1",
        config=_CONFIG,
        now=_NOW,
    )

    assert [view.step for view in views] == ["vast", "clef", "mp4", "generation"]
    assert all(view.mode is StepMode.AUTO for view in views)
    assert all(view.trip_reason is None for view in views)
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        for step in ("vast", "clef", "mp4", StepName.GENERATION):
            assert get_state(connection, "dating/profile_1", step) == EMPTY_STATE
    finally:
        connection.close()


def test_reset_profile_clears_uniq_steps(tmp_path: Path) -> None:
    make_uniq_profile(tmp_path, "uniq", "shorts_ru")
    for step in ("uniq", "uniq_qc"):
        _persist_step(tmp_path, "uniq/shorts_ru", step, StepMode.AUTO)
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        upsert_state(
            connection,
            "uniq/shorts_ru",
            "uniq_qc",
            StepState(3, 6, _NOW.isoformat(), None, None, _NOW.isoformat(), "QC упал"),
            _NOW.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()

    views = service.reset_profile(
        tmp_path,
        "uniq/shorts_ru",
        config=_CONFIG,
        now=_NOW,
    )

    assert [view.step for view in views] == ["uniq", "uniq_qc", "generation"]
    assert all(view.mode is StepMode.AUTO for view in views)
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        assert get_state(connection, "uniq/shorts_ru", "uniq_qc") == EMPTY_STATE
    finally:
        connection.close()


def test_update_step_mode_rejects_a_missing_profile(tmp_path: Path) -> None:
    with pytest.raises(ProfileError):
        service.update_step_mode(
            tmp_path,
            "dating/missing",
            StepName.GENERATION,
            StepMode.AUTO,
            config=_CONFIG,
            now=_NOW,
        )


def test_list_step_views_reports_every_registry_profile(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    add_profile(tmp_path, "dating", "profile_2")
    set_profile_step(tmp_path, "dating/profile_2", step="vast", target=5, refill_at=1)

    views = [view for view in service.list_step_views(tmp_path, _CONFIG) if view.step == "vast"]

    assert [view.profile_id for view in views] == ["profile_1", "profile_2"]
    assert views[0].mode is StepMode.AUTO
    assert views[1].mode is StepMode.AUTO
    assert views[1].target == 5


def test_queue_steps_start_auto_with_their_own_limit(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")

    views = {view.step: view for view in service.list_step_views(tmp_path, _CONFIG)}

    assert views["clef"].mode is StepMode.AUTO
    assert views["mp4"].mode is StepMode.AUTO
    assert views["clef"].limit == 5
    assert views["mp4"].limit == 5
    assert views["vast"].mode is StepMode.AUTO
    assert "uniq" not in views
    assert "uniq_qc" not in views


def test_queue_steps_follow_the_profile_pipeline(tmp_path: Path) -> None:
    add_profile(tmp_path, name="no_text", pipeline=["generation", "assembly"])
    add_profile(tmp_path, name="with_text")
    make_uniq_profile(tmp_path)
    make_uniq_profile(tmp_path, name="shorts_text", pipeline=["generation", "text", "assembly"])
    make_programmatic_profile(tmp_path, category="script", name="posts", profile_type="posts")

    views = service.list_step_views(tmp_path, _CONFIG)
    steps = {
        profile_id: [view.step for view in views if view.profile_id == profile_id]
        for profile_id in {view.profile_id for view in views}
    }

    assert steps == {
        "profile_1": ["vast", "clef", "mp4", "generation"],
        "profile_2": ["vast", "clef", "mp4", "generation"],
        "profile_3": ["uniq", "uniq_qc", "generation"],
        "profile_4": ["uniq", "uniq_qc", "generation"],
        "profile_5": ["card", "image", "generation"],
    }
    modes = {(view.profile_id, view.step): view.mode for view in views}
    assert modes[("profile_3", "uniq_qc")] is StepMode.AUTO
    assert modes[("profile_4", "uniq")] is StepMode.AUTO
    assert modes[("profile_1", "vast")] is StepMode.AUTO


def test_old_rows_of_absent_blocks_are_inert(tmp_path: Path) -> None:
    make_uniq_profile(tmp_path)
    _persist_step(tmp_path, "uniq/shorts_ru", StepName.TEXT, StepMode.MANUAL)
    _persist_step(tmp_path, "uniq/shorts_ru", StepName.ASSEMBLY, StepMode.MANUAL)

    views = [
        view
        for view in service.list_step_views(tmp_path, _CONFIG)
        if view.profile_id == "profile_1"
    ]

    assert [view.step for view in views] == ["uniq", "uniq_qc", "generation"]

    service.update_profile_mode(
        tmp_path,
        "uniq/shorts_ru",
        StepMode.AUTO,
        config=_CONFIG,
        target=3,
        now=_NOW,
    )

    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        assert (
            get_settings(connection, "uniq/shorts_ru", StepName.TEXT, _CONFIG).mode
            is StepMode.MANUAL
        )
        assert get_settings(connection, "uniq/shorts_ru", "uniq", _CONFIG).mode is StepMode.AUTO
        assert (
            get_settings(connection, "uniq/shorts_ru", StepName.ASSEMBLY, _CONFIG).mode
            is StepMode.MANUAL
        )
    finally:
        connection.close()


def test_guard_trip_of_one_profile_leaves_another_profile_untouched(
    connection: Connection,
    _quiet_alerts: list[tuple[str, datetime]],
) -> None:
    first = replace(_SETTINGS, profile_id="dating/profile_1", step=StepName.TEXT)

    for _ in range(6):
        service.record_tick(connection, first, TickOutcome.IDLE, now=_NOW)

    assert (
        get_settings(connection, "dating/profile_1", StepName.TEXT, _CONFIG).mode is StepMode.MANUAL
    )
    assert (
        get_settings(connection, "dating/profile_2", StepName.TEXT, _CONFIG).mode is StepMode.AUTO
    )
    assert get_state(connection, "dating/profile_2", StepName.TEXT) == EMPTY_STATE


def test_send_trip_alert_uses_the_shared_critical_service(
    connection: Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[AlertKind, str, int]] = []

    monkeypatch.setattr(service, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(
        service,
        "load_runtime_config",
        lambda *_args, **_kwargs: SimpleNamespace(alerts=SimpleNamespace(cooldown=3600)),
    )
    monkeypatch.setattr(service, "load_alert_times", lambda _connection: {})

    def _send(
        kind: AlertKind,
        text: str,
        *,
        settings: object,
        last_sent: object,
        cooldown: int,
        now: datetime,
    ) -> datetime:
        seen.append((kind, text, cooldown))
        assert now == _NOW
        return now

    monkeypatch.setattr(service, "send_critical", _send)

    assert service._send_trip_alert(connection, "текст", _NOW) == _NOW
    assert seen == [(AlertKind.STEP_TRIPPED, "текст", 3600)]


def test_send_trip_alert_propagates_config_errors(
    connection: Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail(*_args: object, **_kwargs: object) -> object:
        raise ConfigError("нет конфига")

    monkeypatch.setattr(service, "load_runtime_config", _fail)

    with pytest.raises(ConfigError):
        service._send_trip_alert(connection, "текст", _NOW)


def test_list_step_views_wraps_connect_and_database_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(tmp_path, "dating", "profile_1")

    def _no_connect(*_args: object, **_kwargs: object) -> Connection:
        raise OSError("disk is gone")

    monkeypatch.setattr(service, "connect", _no_connect)
    with pytest.raises(ProfileStorageError):
        service.list_step_views(tmp_path, _CONFIG)

    monkeypatch.undo()
    original = step_store.get_settings

    def _fail(*_args: object, **_kwargs: object) -> StepSettings:
        raise OperationalError("table is locked")

    monkeypatch.setattr(step_store, "get_settings", _fail)
    with pytest.raises(ProfileStorageError):
        service.list_step_views(tmp_path, _CONFIG)
    monkeypatch.setattr(step_store, "get_settings", original)


def test_list_step_views_skips_broken_and_empty_profiles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    add_profile(tmp_path, "dating", "profile_2")

    def _pipeline(profile: object) -> tuple[object, ...]:
        if getattr(profile, "id", "").endswith("profile_1"):
            raise ProfileError("broken recipe")
        return ()

    monkeypatch.setattr(service, "_pipeline_steps", _pipeline)

    assert service.list_step_views(tmp_path, _CONFIG) == ()


def test_reset_step_wraps_connect_and_database_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(tmp_path, "dating", "profile_1")

    def _no_connect(*_args: object, **_kwargs: object) -> Connection:
        raise OperationalError("disk is gone")

    monkeypatch.setattr(service, "connect", _no_connect)
    with pytest.raises(ProfileStorageError):
        service.reset_step(
            tmp_path,
            "dating/profile_1",
            StepName.GENERATION,
            config=_CONFIG,
            now=_NOW,
        )

    monkeypatch.undo()
    real_connect = connect

    def _fail(*_args: object, **_kwargs: object) -> object:
        raise OperationalError("table is locked")

    monkeypatch.setattr(service, "connect", real_connect)
    monkeypatch.setattr(service, "reset", _fail)
    with pytest.raises(ProfileStorageError):
        service.reset_step(
            tmp_path,
            "dating/profile_1",
            StepName.GENERATION,
            config=_CONFIG,
            now=_NOW,
        )


def test_reset_profile_wraps_connect_and_rolls_back_database_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(tmp_path, "dating", "profile_1")

    def _no_connect(*_args: object, **_kwargs: object) -> Connection:
        raise OSError("disk is gone")

    monkeypatch.setattr(service, "connect", _no_connect)
    with pytest.raises(ProfileStorageError):
        service.reset_profile(tmp_path, "dating/profile_1", config=_CONFIG, now=_NOW)

    monkeypatch.undo()
    rolled_back: list[bool] = []

    class _Connection:
        def rollback(self) -> None:
            rolled_back.append(True)
            raise OperationalError("rollback failed")

        def close(self) -> None:
            return None

    def _fail(*_args: object, **_kwargs: object) -> object:
        raise OperationalError("table is locked")

    monkeypatch.setattr(service, "connect", lambda *_a, **_k: _Connection())
    monkeypatch.setattr(step_store, "get_settings", _fail)
    with pytest.raises(ProfileStorageError):
        service.reset_profile(tmp_path, "dating/profile_1", config=_CONFIG, now=_NOW)
    assert rolled_back == [True]


def test_send_trip_alert_returns_none_when_not_sent(
    connection: Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(
        service,
        "load_runtime_config",
        lambda *_args, **_kwargs: SimpleNamespace(alerts=SimpleNamespace(cooldown=3600)),
    )
    monkeypatch.setattr(service, "load_alert_times", lambda _connection: {})
    monkeypatch.setattr(service, "send_critical", lambda *_a, **_k: None)

    assert service._send_trip_alert(connection, "текст", _NOW) is None
