"""Filter flow: one journaled tick without a browser."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.unit.flows.server_flow_helpers import imported_modules, source_text
from tests.unit.supplier.supplier_helpers import make_runtime, make_supplier_settings

from content_factory.config.settings import Settings
from content_factory.db.connection import connect
from content_factory.flows.filter import flow as flow_module
from content_factory.schemas.supplier.results import BatchReport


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

    monkeypatch.setattr(flow_module, "run_filter_batch", fake)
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


def test_filter_flow_runs_one_tick_and_writes_the_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, seen = _patch(
        monkeypatch,
        tmp_path,
        lambda: BatchReport(taken=2, produced=1, skipped=1),
    )

    result = flow_module.filter_batch.fn()

    assert result == "done:1"
    assert seen["data_dir"] == tmp_path / "app_data"
    assert str(seen["owner"]).startswith("filter:")
    row = _run_row(db_path)
    assert row["flow"] == "filter"
    assert row["taken"] == 2
    assert row["produced"] == 1
    assert row["skipped"] == 1
    assert row["status"] == "done"
    assert row["error"] is None
    assert row["finished_at"] is not None


def test_filter_flow_marks_an_empty_queue_as_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, _ = _patch(monkeypatch, tmp_path, lambda: BatchReport())

    result = flow_module.filter_batch.fn()

    assert result == "empty"
    row = _run_row(db_path)
    assert row["status"] == "empty"
    assert row["error"] is None


def test_filter_flow_records_a_crashed_tick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail() -> BatchReport:
        raise RuntimeError("boom")

    db_path, _ = _patch(monkeypatch, tmp_path, fail)

    result = flow_module.filter_batch.fn()

    assert result == "failed"
    row = _run_row(db_path)
    assert row["status"] == "failed"
    assert "RuntimeError: boom" in str(row["error"])


def test_filter_flow_is_metadata_only_and_uses_the_capsule_entry() -> None:
    imports = imported_modules(flow_module)
    source = source_text(flow_module)

    assert "content_factory.services.supplier.service" in imports
    assert not any(
        name.endswith(("supplier.mcp", "supplier.downloader", "supplier.frames"))
        for name in imports
    )
    assert "open_profile" not in source
    assert "download_videos" not in source
