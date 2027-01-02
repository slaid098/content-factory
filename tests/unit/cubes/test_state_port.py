"""Durable item state port: binding, commits, rollback and context adapter."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from content_factory.db import production_items as queue
from content_factory.db.connection import connect
from content_factory.exceptions.cubes import CubeTransientError
from content_factory.schemas.cubes.contract import CubeContext
from content_factory.services.cubes import state as state_module
from content_factory.services.cubes.state import ItemStatePort, checkpoint, load_state

_NOW = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
_PROFILE = "dating/profile_1"
_STEP = "llm_step"


def _context(tmp_path: Path) -> CubeContext:
    work = tmp_path / "work"
    data = tmp_path / "data"
    work.mkdir()
    data.mkdir()
    return CubeContext(data_dir=data, work_dir=work)


def _claimed(connection: Any, *, item_key: str = "item-1") -> list[queue.ProductionItem]:
    """Enqueue and claim one row owned by ``worker-1``."""
    assert queue.enqueue(
        connection,
        profile_id=_PROFILE,
        variant_id="main",
        item_key=item_key,
        step_id=_STEP,
        inputs={},
        now=_NOW,
    )
    connection.commit()
    rows = queue.claim(
        connection,
        profile_id=_PROFILE,
        owner="worker-1",
        now=_NOW,
        limit=1,
    )
    connection.commit()
    return rows


def test_bind_exposes_connection_adapters_and_release_drops_them(tmp_path: Path) -> None:
    connection = connect(tmp_path / "data" / "db" / "db.sqlite3")
    try:
        rows = _claimed(connection)
        port = ItemStatePort()

        assert port.connection is None
        assert port.now is None
        assert port.text_bank is None
        assert port.audio_rotation is None

        port.bind(connection, rows, owner="worker-1", now=_NOW)

        assert port.connection is connection
        assert port.now == _NOW
        assert port.text_bank is not None
        assert port.audio_rotation is not None

        port.release()

        assert port.connection is None
        assert port.now is None
        assert port.text_bank is None
        assert port.audio_rotation is None
    finally:
        connection.close()


def test_checkpoint_commits_the_state_and_journal(tmp_path: Path) -> None:
    connection = connect(tmp_path / "data" / "db" / "db.sqlite3")
    try:
        rows = _claimed(connection)
        port = ItemStatePort()
        port.bind(connection, rows, owner="worker-1", now=_NOW)

        assert port.checkpoint("item-1", {"stage": 2}, reason="шаг", data={"extra": True})

        row = queue.get_item(
            connection,
            profile_id=_PROFILE,
            variant_id="main",
            item_key="item-1",
            step_id=_STEP,
        )
        assert row is not None
        assert row.state == {"stage": 2}
        journal = connection.execute(
            "SELECT reason, data FROM production_item_journal WHERE event = 'state'"
        ).fetchone()
        assert journal is not None
        assert journal[0] == "шаг"
        assert json.loads(journal[1])["extra"] is True
    finally:
        connection.close()


def test_checkpoint_returns_false_when_the_row_or_binding_is_absent(tmp_path: Path) -> None:
    connection = connect(tmp_path / "data" / "db" / "db.sqlite3")
    try:
        rows = _claimed(connection)
        port = ItemStatePort()
        port.bind(connection, rows, owner="worker-1", now=_NOW)

        assert port.checkpoint("missing", {"stage": 1}, reason="шаг") is False

        port.release()
        assert port.checkpoint("item-1", {"stage": 1}, reason="шаг") is False
    finally:
        connection.close()


def test_checkpoint_rolls_back_when_the_owner_lost_the_lease(tmp_path: Path) -> None:
    connection = connect(tmp_path / "data" / "db" / "db.sqlite3")
    try:
        rows = _claimed(connection)
        port = ItemStatePort()
        port.bind(connection, rows, owner="stranger", now=_NOW)

        assert port.checkpoint("item-1", {"stage": 3}, reason="шаг") is False
    finally:
        connection.close()


def test_checkpoint_wraps_database_errors_as_transient(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = connect(tmp_path / "data" / "db" / "db.sqlite3")
    try:
        rows = _claimed(connection)
        port = ItemStatePort()
        port.bind(connection, rows, owner="worker-1", now=_NOW)

        def fail(*_args: object, **_kwargs: object) -> bool:
            raise RuntimeError("database is locked")

        monkeypatch.setattr(state_module.queue, "update_state", fail)

        with pytest.raises(CubeTransientError, match="не удалось сохранить состояние"):
            port.checkpoint("item-1", {"stage": 4}, reason="шаг")
    finally:
        connection.close()


def test_load_state_returns_a_detached_mapping_copy(tmp_path: Path) -> None:
    context = _context(tmp_path)
    from content_factory.schemas.cubes.contract import CubeItem

    item = CubeItem(key="a", state={"nested": {"value": 1}})
    loaded = load_state(item)

    assert loaded == {"nested": {"value": 1}}
    loaded["nested"]["value"] = 2
    assert item.state == {"nested": {"value": 1}}
    assert load_state(CubeItem(key="b")) == {}
    assert context.state is None


def test_checkpoint_uses_none_or_callable_ports(tmp_path: Path) -> None:
    context = _context(tmp_path)

    assert checkpoint(context, "item-1", {"a": 1}, reason="шаг") is True

    calls: list[dict[str, Any]] = []

    class Port:
        def checkpoint(self, item_key: str, state: Any, **kwargs: Any) -> bool:
            calls.append({"item_key": item_key, "state": state, **kwargs})
            return True

    bound = context.model_copy(update={"state": Port()})
    assert checkpoint(bound, "item-1", {"a": 1}, reason="шаг", data={"b": 2}) is True
    assert calls[0]["data"] == {"b": 2}

    callable_calls: list[tuple[str, Any]] = []

    def port(item_key: str, state: Any, **_kwargs: Any) -> None:
        callable_calls.append((item_key, state))

    callable_context = context.model_copy(update={"state": port})
    assert checkpoint(callable_context, "item-2", {"c": 3}, reason="шаг") is True
    assert callable_calls == [("item-2", {"c": 3})]

    broken_context = context.model_copy(update={"state": SimpleNamespace()})
    assert checkpoint(broken_context, "item-3", {}, reason="шаг") is False

    false_context = context.model_copy(update={"state": lambda *_args, **_kwargs: False})
    assert checkpoint(false_context, "item-4", {}, reason="шаг") is False
