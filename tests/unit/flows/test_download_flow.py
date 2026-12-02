"""Download flow: one journaled tick without a browser."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.unit.flows.server_flow_helpers import imported_modules, source_text
from tests.unit.supplier.supplier_helpers import make_runtime, make_supplier_settings

from content_factory.config.settings import Settings
from content_factory.db.connection import connect
from content_factory.db.runtime_state import load_state
from content_factory.flows.download import flow as flow_module
from content_factory.schemas.notify.alert import AlertKind
from content_factory.schemas.supplier.results import BatchReport
from content_factory.services.supplier import alerting


def _patch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    work: Callable[[], BatchReport],
) -> tuple[Path, dict[str, Any]]:
    data_dir = tmp_path / "app_data"
    settings = Settings(
        data_dir=data_dir,
        telegram_bot_token=None,
        telegram_chat_id=None,
    )
    seen: dict[str, Any] = {}
    monkeypatch.setattr(flow_module, "get_settings", lambda: settings)
    monkeypatch.setattr(flow_module, "prepare_data_dirs", lambda value: None)
    monkeypatch.setattr(flow_module, "load_runtime_config", lambda path: make_runtime())
    monkeypatch.setattr(flow_module, "load_supplier_settings", make_supplier_settings)

    def fake(**kwargs: Any) -> BatchReport:
        seen.update(kwargs)
        return work()

    monkeypatch.setattr(flow_module, "run_download_batch", fake)
    return data_dir / "db" / "db.sqlite3", seen


def _run_row(db_path: Path) -> dict[str, object]:
    connection = connect(db_path)
    try:
        row = connection.execute(
            """
            SELECT flow, taken, produced, skipped, status, error, finished_at
            FROM flow_runs
            """
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return {
        "flow": row["flow"],
        "taken": row["taken"],
        "produced": row["produced"],
        "skipped": row["skipped"],
        "status": row["status"],
        "error": row["error"],
        "finished_at": row["finished_at"],
    }


def test_download_flow_runs_one_tick_and_writes_the_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, seen = _patch(
        monkeypatch,
        tmp_path,
        lambda: BatchReport(taken=3, produced=2, skipped=1),
    )

    result = flow_module.download_batch.fn()

    assert result == "done:2"
    assert seen["data_dir"] == tmp_path / "app_data"
    assert str(seen["owner"]).startswith("download:")
    row = _run_row(db_path)
    assert row["flow"] == "download"
    assert row["taken"] == 3
    assert row["produced"] == 2
    assert row["skipped"] == 1
    assert row["status"] == "done"
    assert row["error"] is None
    assert row["finished_at"] is not None


def test_download_flow_marks_an_empty_queue_as_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, _ = _patch(monkeypatch, tmp_path, lambda: BatchReport())

    result = flow_module.download_batch.fn()

    assert result == "empty"
    row = _run_row(db_path)
    assert row["status"] == "empty"
    assert row["error"] is None


def test_download_flow_records_a_crashed_tick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail() -> BatchReport:
        raise RuntimeError("boom")

    db_path, _ = _patch(monkeypatch, tmp_path, fail)

    result = flow_module.download_batch.fn()

    assert result == "failed"
    row = _run_row(db_path)
    assert row["status"] == "failed"
    assert "RuntimeError: boom" in str(row["error"])


def test_download_flow_does_not_touch_the_browser() -> None:
    imports = imported_modules(flow_module)
    source = source_text(flow_module)

    assert not any(name.endswith("supplier.mcp") for name in imports)
    assert "mcpclient" not in source
    assert "open_profile" not in source


def _flow_state(db_path: Path, flow: str) -> dict[str, object] | None:
    connection = connect(db_path)
    try:
        row = connection.execute(
            "SELECT paused_until, pause_reason FROM flow_state WHERE flow = ?",
            (flow,),
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        return None
    return {
        "paused_until": row["paused_until"],
        "pause_reason": row["pause_reason"],
    }


def test_broken_link_wave_pauses_download_not_filter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, _ = _patch(
        monkeypatch,
        tmp_path,
        lambda: BatchReport(taken=5, produced=2, broken=3),
    )
    alerts: list[AlertKind] = []
    now = datetime.now(UTC)

    def send(kind: AlertKind, text: str, **kwargs: object) -> datetime:
        alerts.append(kind)
        return now

    monkeypatch.setattr(alerting, "send_critical", send)

    result = flow_module.download_batch.fn()

    assert result == "done:2"
    state = _flow_state(db_path, "download")
    assert state is not None
    assert "битые ссылки" in str(state["pause_reason"])
    remaining = datetime.fromisoformat(str(state["paused_until"])) - datetime.now(UTC)
    assert timedelta(minutes=59) < remaining <= timedelta(hours=1)
    assert alerts == [AlertKind.ALL_DOWNLOADS_FAILED]
    assert _flow_state(db_path, "filter") is None


def test_empty_tick_does_not_mark_production(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, _ = _patch(monkeypatch, tmp_path, lambda: BatchReport())

    result = flow_module.download_batch.fn()

    assert result == "empty"
    connection = connect(db_path)
    try:
        state = load_state(connection)
    finally:
        connection.close()
    assert state.last_production_at is None
