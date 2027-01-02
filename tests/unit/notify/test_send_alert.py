"""The single alert entry point: cooldown, persistence and problem kinds."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from content_factory.config.settings import Settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.runtime_state import load_alert_times, save_alert_time
from content_factory.flows.titles import flow as titles_flow
from content_factory.schemas.notify.alert import ALERT_COOLDOWN, AlertKind
from content_factory.services.notify import client as notify_client
from content_factory.services.notify import service
from content_factory.services.steps import service as steps_service
from content_factory.services.supplier import alerting

_NOW = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)


def _settings(data_dir: Path, **overrides: object) -> Settings:
    base = Settings(
        data_dir=data_dir,
        telegram_bot_token="token",
        telegram_chat_id="42",
    )
    return base.model_copy(update=overrides)


def _db_path(data_dir: Path) -> Path:
    return data_dir / DB_DIR / DB_FILENAME


def _use(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setattr(service, "get_settings", lambda: settings)


def _record_alerts(monkeypatch: pytest.MonkeyPatch, *, result: bool = True) -> list[AlertKind]:
    calls: list[AlertKind] = []

    def fake_send(_settings: Settings, kind: AlertKind, _text: str) -> bool:
        calls.append(kind)
        return result

    monkeypatch.setattr(notify_client, "send_message", fake_send)
    return calls


def _seed(data_dir: Path, kind: AlertKind, sent_at: datetime) -> None:
    connection = connect(_db_path(data_dir))
    try:
        save_alert_time(connection, kind.value, sent_at)
    finally:
        connection.close()


def _stored(data_dir: Path) -> dict[str, datetime]:
    connection = connect(_db_path(data_dir))
    try:
        return load_alert_times(connection)
    finally:
        connection.close()


def test_the_alert_cooldown_is_one_hour() -> None:
    assert ALERT_COOLDOWN == 3600.0


def test_first_alert_is_sent_and_its_attempt_is_recorded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use(monkeypatch, _settings(tmp_path))
    calls = _record_alerts(monkeypatch)

    result = service.send_alert(AlertKind.CAPTCHA_STREAK, "капча", now=_NOW)

    assert result == _NOW
    assert calls == [AlertKind.CAPTCHA_STREAK]
    assert _stored(tmp_path) == {AlertKind.CAPTCHA_STREAK.value: _NOW}


def test_same_kind_within_the_hour_is_suppressed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use(monkeypatch, _settings(tmp_path))
    calls = _record_alerts(monkeypatch)
    earlier = _NOW - timedelta(minutes=30)
    _seed(tmp_path, AlertKind.CAPTCHA_STREAK, earlier)

    result = service.send_alert(AlertKind.CAPTCHA_STREAK, "капча", now=_NOW)

    assert result is None
    assert calls == []
    assert _stored(tmp_path) == {AlertKind.CAPTCHA_STREAK.value: earlier}


def test_the_cooldown_boundary_allows_a_new_send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use(monkeypatch, _settings(tmp_path))
    calls = _record_alerts(monkeypatch)
    _seed(tmp_path, AlertKind.CAPTCHA_STREAK, _NOW - timedelta(seconds=ALERT_COOLDOWN + 1))

    result = service.send_alert(AlertKind.CAPTCHA_STREAK, "капча", now=_NOW)

    assert result == _NOW
    assert calls == [AlertKind.CAPTCHA_STREAK]


def test_another_kind_is_not_blocked_by_the_cooldown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use(monkeypatch, _settings(tmp_path))
    calls = _record_alerts(monkeypatch)
    _seed(tmp_path, AlertKind.ZERO_PRODUCTION, _NOW - timedelta(minutes=1))

    result = service.send_alert(AlertKind.CAPTCHA_STREAK, "капча", now=_NOW)

    assert result == _NOW
    assert calls == [AlertKind.CAPTCHA_STREAK]


@pytest.mark.parametrize(
    "kind",
    [AlertKind.RENT_FAILED, AlertKind.SERVER_KILLED, AlertKind.GENERATION_PAUSED],
)
def test_generation_problem_kinds_are_sent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: AlertKind,
) -> None:
    _use(monkeypatch, _settings(tmp_path))
    calls = _record_alerts(monkeypatch)

    result = service.send_alert(kind, "проблема", now=_NOW)

    assert result == _NOW
    assert calls == [kind]
    assert _stored(tmp_path) == {kind.value: _NOW}


def test_missing_telegram_credentials_is_a_noop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use(monkeypatch, _settings(tmp_path, telegram_bot_token=None))
    calls = _record_alerts(monkeypatch)

    result = service.send_alert(AlertKind.SUPPLIER_CRASH, "boom", now=_NOW)

    assert result is None
    assert calls == []
    assert not _db_path(tmp_path).exists()


def test_telegram_failure_is_best_effort_and_the_attempt_is_recorded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use(monkeypatch, _settings(tmp_path))
    calls = _record_alerts(monkeypatch, result=False)

    result = service.send_alert(AlertKind.SUPPLIER_CRASH, "boom", now=_NOW)

    assert result is None
    assert calls == [AlertKind.SUPPLIER_CRASH]
    assert _stored(tmp_path) == {AlertKind.SUPPLIER_CRASH.value: _NOW}
    assert (
        service.send_alert(AlertKind.SUPPLIER_CRASH, "boom", now=_NOW + timedelta(minutes=1))
        is None
    )


def test_database_failure_does_not_raise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use(monkeypatch, _settings(tmp_path))
    _record_alerts(monkeypatch)

    def _fail(_path: Path) -> object:
        raise DatabaseError("db is down")

    monkeypatch.setattr(service, "connect", _fail)

    assert service.send_alert(AlertKind.SUPPLIER_CRASH, "boom", now=_NOW) is None


def test_ready_events_are_not_alert_kinds() -> None:
    ready = {"done", "ready", "success", "finished", "completed", "published", "generated"}
    assert ready.isdisjoint({kind.value for kind in AlertKind})


def test_point_cooldown_wrappers_are_gone() -> None:
    assert not hasattr(service, "send_critical")
    assert not hasattr(alerting, "send_critical")
    assert not hasattr(steps_service, "send_critical")
    assert not hasattr(titles_flow, "send_critical")
