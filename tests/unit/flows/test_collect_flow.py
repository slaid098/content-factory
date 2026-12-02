"""Collector flow: one window tick and its flow_runs row."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.unit.supplier.supplier_helpers import make_runtime, make_supplier_settings

from content_factory.config.settings import Settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.exceptions.errors import SupplierError
from content_factory.flows.collect import flow as module
from content_factory.schemas.supplier.collect import CollectOutcome, CollectResult


def _patch(
    monkeypatch: pytest.MonkeyPatch,
    data_dir: Path,
    window: object,
) -> None:
    settings = Settings(
        data_dir=data_dir,
        telegram_bot_token=None,
        telegram_chat_id=None,
    )
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(module, "load_runtime_config", lambda path: make_runtime())
    monkeypatch.setattr(module, "load_supplier_settings", lambda: make_supplier_settings())
    if callable(window):
        monkeypatch.setattr(module, "collect_window", window)
    else:
        monkeypatch.setattr(module, "collect_window", lambda **kwargs: window)


def _flow_run(data_dir: Path) -> object:
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return connection.execute(
            "SELECT status, taken, produced, skipped, error FROM flow_runs "
            "WHERE flow = 'collect' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        connection.close()


def test_collect_flow_returns_the_outcome_and_writes_the_counters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(
        monkeypatch,
        tmp_path,
        CollectResult(CollectOutcome.DONE, queries_run=2, skipped=1, stored=3),
    )

    result = module.collect.fn()

    assert result == "done"
    row = _flow_run(tmp_path)
    assert row is not None
    assert row["status"] == "done"
    assert (row["taken"], row["produced"], row["skipped"]) == (2, 3, 1)
    assert row["error"] is None


def test_collect_flow_marks_an_empty_tick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch, tmp_path, CollectResult(CollectOutcome.ENOUGH_STOCK))

    result = module.collect.fn()

    assert result == "enough_stock"
    row = _flow_run(tmp_path)
    assert row is not None
    assert row["status"] == "empty"
    assert (row["taken"], row["produced"], row["skipped"]) == (0, 0, 0)


def test_collect_flow_records_a_supplier_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(**kwargs: object) -> CollectResult:
        raise SupplierError("no profile")

    _patch(monkeypatch, tmp_path, fail)

    result = module.collect.fn()

    assert result == "supplier_error"
    row = _flow_run(tmp_path)
    assert row is not None
    assert row["status"] == "failed"
    assert row["error"] == "no profile"
