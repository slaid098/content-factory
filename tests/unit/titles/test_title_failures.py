"""Failure streaks of title assignment and the stuck-files alert."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr

from content_factory.config.settings import TitlesSettings, get_settings
from content_factory.constants import CONTENT_DIR, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError, OperationalError
from content_factory.db.titles import (
    TitleFailureRow,
    clear_failure,
    list_failures,
    load_titles,
    prune_failures,
    record_failure,
)
from content_factory.exceptions.titles import TitleError
from content_factory.flows.titles import flow as titles_flow
from content_factory.schemas.content.titles import TitlePassResult
from content_factory.schemas.database.port import Connection, Cursor, Params
from content_factory.schemas.notify.alert import AlertKind
from content_factory.services.notify import client as notify_client
from content_factory.services.titles import service as titles_service
from content_factory.services.titles.service import assign_titles

_NOW = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
_LATER = _NOW + timedelta(minutes=10)
_SHA = "a" * 64


def _db_path(data_dir: Path) -> Path:
    return data_dir / DB_DIR / DB_FILENAME


def _settings() -> TitlesSettings:
    return TitlesSettings(OPENAI_API_KEY=SecretStr("test-secret"))


def _failures(data_dir: Path) -> list[TitleFailureRow]:
    connection = connect(_db_path(data_dir))
    try:
        return list_failures(connection)
    finally:
        connection.close()


def _video(data_dir: Path, sha256: str = _SHA, language: str = "ru") -> Path:
    path = data_dir / CONTENT_DIR / language / f"{sha256}.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"video")
    return path


def _fail_extract(monkeypatch: pytest.MonkeyPatch, failing: frozenset[str]) -> None:
    def fake_extract(path: Path, duration: int | None) -> tuple[bytes, ...]:
        del duration
        if path.stem in failing:
            raise TitleError("битый mp4")
        return (path.stem.encode(),)

    monkeypatch.setattr(titles_service, "extract_frames", fake_extract)


def _title_success(monkeypatch: pytest.MonkeyPatch) -> None:
    _fail_extract(monkeypatch, frozenset())

    def fake_generate(
        frames: tuple[bytes, ...],
        language: str,
        description: str,
        query: str,
        recent: list[str],
        settings: TitlesSettings,
        *,
        model: str,
        rules: str,
    ) -> tuple[str, ...]:
        del language, description, query, recent, settings, model, rules
        tag = frames[0].decode()[:6].translate(str.maketrans("abc", "абв"))
        return (f"Название файла {tag}",)

    monkeypatch.setattr(titles_service, "generate_titles", fake_generate)


def test_record_failure_counts_the_streak_and_keeps_the_first_moment(
    tmp_path: Path,
) -> None:
    connection = connect(_db_path(tmp_path))
    try:
        assert record_failure(connection, _SHA, "нет кадров", now=_NOW) == 1
        assert record_failure(connection, _SHA, "битый mp4", now=_LATER) == 2

        rows = list_failures(connection)
        assert len(rows) == 1
        assert rows[0].sha256 == _SHA
        assert rows[0].failures == 2
        assert rows[0].first_failed_at == _NOW.isoformat()
        assert rows[0].last_failed_at == _LATER.isoformat()
        assert rows[0].last_error == "битый mp4"
    finally:
        connection.close()


def test_clear_failure_drops_the_streak(tmp_path: Path) -> None:
    connection = connect(_db_path(tmp_path))
    try:
        record_failure(connection, _SHA, "нет кадров", now=_NOW)

        clear_failure(connection, _SHA)
        assert list_failures(connection) == []
    finally:
        connection.close()


def test_prune_failures_removes_only_missing_files(tmp_path: Path) -> None:
    connection = connect(_db_path(tmp_path))
    try:
        record_failure(connection, _SHA, "нет кадров", now=_NOW)
        record_failure(connection, "b" * 64, "нет кадров", now=_NOW)

        assert prune_failures(connection, {_SHA}) == 1
        assert [row.sha256 for row in list_failures(connection)] == [_SHA]
    finally:
        connection.close()


def test_assign_titles_records_a_failure_and_still_names_other_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = _video(tmp_path, _SHA)
    _video(tmp_path, "b" * 64)
    _title_success(monkeypatch)
    _fail_extract(monkeypatch, frozenset({_SHA}))

    result = assign_titles(tmp_path, _settings(), now=_NOW)

    assert result == TitlePassResult(candidates=2, titled=1, skipped=1, failed=1, stuck=())
    rows = _failures(tmp_path)
    assert [(row.sha256, row.failures) for row in rows] == [(_SHA, 1)]
    assert load_titles(_db_path(tmp_path), ["b" * 64]) != {}
    assert broken.exists() is True


def test_assign_titles_marks_a_file_stuck_exactly_on_the_third_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _video(tmp_path)
    _fail_extract(monkeypatch, frozenset({_SHA}))
    connection = connect(_db_path(tmp_path))
    try:
        record_failure(connection, _SHA, "битый mp4", now=_NOW)
        record_failure(connection, _SHA, "битый mp4", now=_LATER)
    finally:
        connection.close()

    first = assign_titles(tmp_path, _settings(), now=_NOW)
    second = assign_titles(tmp_path, _settings(), now=_NOW)

    assert first.failed == 1
    assert first.stuck == (str(path),)
    assert second.failed == 1
    assert second.stuck == ()
    rows = _failures(tmp_path)
    assert [(row.sha256, row.failures) for row in rows] == [(_SHA, 4)]


def test_assign_titles_clears_the_streak_after_a_title_is_saved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _video(tmp_path)
    _title_success(monkeypatch)
    connection = connect(_db_path(tmp_path))
    try:
        record_failure(connection, _SHA, "битый mp4", now=_NOW)
    finally:
        connection.close()

    result = assign_titles(tmp_path, _settings(), now=_NOW)

    assert result == TitlePassResult(candidates=1, titled=1, skipped=0, failed=0, stuck=())
    assert _failures(tmp_path) == []


def test_assign_titles_prunes_the_streak_of_a_missing_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _video(tmp_path)
    _title_success(monkeypatch)
    connection = connect(_db_path(tmp_path))
    try:
        record_failure(connection, "c" * 64, "битый mp4", now=_NOW)
    finally:
        connection.close()

    assign_titles(tmp_path, _settings(), now=_NOW)

    assert _failures(tmp_path) == []


def test_assign_titles_survives_a_counter_database_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _video(tmp_path)
    _fail_extract(monkeypatch, frozenset({_SHA}))

    def broken_record(*_args: object, **_kwargs: object) -> int:
        raise OperationalError("table is locked")

    monkeypatch.setattr(titles_service, "record_failure", broken_record)

    result = assign_titles(tmp_path, _settings(), now=_NOW)

    assert result.failed == 1
    assert result.stuck == ()


class _AbortOnCounterFailure:
    """Connection that aborts like PostgreSQL after a failed counter write."""

    def __init__(self, inner: Connection) -> None:
        self._inner = inner
        self._aborted = False
        self.rollbacks = 0

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)

    def execute(self, sql: str, params: Params = ()) -> Cursor:
        if self._aborted:
            raise OperationalError("current transaction is aborted")
        if sql.lstrip().startswith("INSERT INTO title_failures"):
            self._aborted = True
            raise DatabaseError("title_failures недоступна")
        return self._inner.execute(sql, params)

    def rollback(self) -> None:
        self.rollbacks += 1
        self._aborted = False
        self._inner.rollback()


def test_assign_titles_rolls_back_an_aborted_counter_and_titles_the_next_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _video(tmp_path, _SHA)
    _video(tmp_path, "b" * 64)
    _title_success(monkeypatch)
    _fail_extract(monkeypatch, frozenset({_SHA}))
    real_connect = titles_service.connect
    opened: list[_AbortOnCounterFailure] = []

    def fake_connect(path: Path) -> Connection:
        connection = _AbortOnCounterFailure(real_connect(path))
        opened.append(connection)
        return connection

    monkeypatch.setattr(titles_service, "connect", fake_connect)

    result = assign_titles(tmp_path, _settings(), now=_NOW)

    assert result == TitlePassResult(candidates=2, titled=1, skipped=1, failed=1, stuck=())
    assert len(opened) == 1
    assert opened[0].rollbacks == 1
    assert load_titles(_db_path(tmp_path), ["b" * 64]) != {}


def test_titles_flow_sends_one_alert_when_a_file_becomes_stuck(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "chat")
    get_settings.cache_clear()
    path = _video(tmp_path)
    _fail_extract(monkeypatch, frozenset({_SHA}))
    monkeypatch.setattr(titles_flow, "load_titles_settings", _settings)
    messages: list[tuple[AlertKind, str]] = []

    def fake_send(settings: object, kind: AlertKind, text: str) -> bool:
        del settings
        messages.append((kind, text))
        return True

    monkeypatch.setattr(notify_client, "send_message", fake_send)
    try:
        outcomes = [titles_flow.titles.fn() for _ in range(4)]
    finally:
        get_settings.cache_clear()

    assert outcomes == [
        "titled=0 skipped=1 failed=1 stuck=0",
        "titled=0 skipped=1 failed=1 stuck=0",
        "titled=0 skipped=1 failed=1 stuck=1",
        "titled=0 skipped=1 failed=1 stuck=0",
    ]
    assert len(messages) == 1
    kind, text = messages[0]
    assert kind is AlertKind.TITLES_STUCK
    assert "1" in text
    assert str(path) in text
