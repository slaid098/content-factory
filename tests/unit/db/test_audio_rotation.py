"""Audio rotation storage: migration 0037, atomic cursor and restart survival."""

from __future__ import annotations

import importlib
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from content_factory.db import audio_rotation as rotation_db
from content_factory.db.connection import connect
from content_factory.db.migrations.runner import applied_versions
from content_factory.services.cubes.state import ItemStatePort

_NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
_PROFILE = "dating/profile_1"
_KEY = "music"


def _connection(tmp_path: Path) -> tuple[Any, Path]:
    path = tmp_path / "data" / "db" / "db.sqlite3"
    return connect(path), path


def _claim(
    connection: Any,
    item: str,
    count: int = 9,
    key: str = _KEY,
    profile: str = _PROFILE,
) -> int:
    connection.begin()
    try:
        index = rotation_db.claim_track(
            connection,
            profile_id=profile,
            rotation_key=key,
            track_count=count,
            item_key=item,
            now=_NOW,
        )
    except BaseException:
        connection.rollback()
        raise
    connection.commit()
    return index


def test_migration_0037_creates_the_tables_and_is_idempotent(tmp_path: Path) -> None:
    connection, _path = _connection(tmp_path)
    try:
        assert "0037" in applied_versions(connection)
        assert connection.has_table("profile_audio_rotation")
        assert connection.has_table("profile_audio_rotation_claims")
        assert connection.columns("profile_audio_rotation") == {
            "profile_id",
            "rotation_key",
            "cursor_index",
            "updated_at",
        }
        assert connection.columns("profile_audio_rotation_claims") == {
            "profile_id",
            "rotation_key",
            "item_key",
            "track_index",
            "created_at",
        }
        migration = importlib.import_module("content_factory.db.migrations.0037_audio_rotation")
        migration.apply(connection)
        migration.apply(connection)
    finally:
        connection.close()


def test_claim_walks_the_whole_cycle_and_returns_to_the_first_track(tmp_path: Path) -> None:
    connection, _path = _connection(tmp_path)
    try:
        assert rotation_db.get_cursor(connection, profile_id=_PROFILE, rotation_key=_KEY) == 0
        first_nine = [_claim(connection, f"item-{index}") for index in range(9)]
        assert first_nine == list(range(9))
        assert rotation_db.get_cursor(connection, profile_id=_PROFILE, rotation_key=_KEY) == 9
        assert _claim(connection, "item-9") == 0
        assert _claim(connection, "item-10") == 1
    finally:
        connection.close()


def test_claim_of_the_same_item_is_idempotent_and_does_not_advance(tmp_path: Path) -> None:
    connection, _path = _connection(tmp_path)
    try:
        assert _claim(connection, "retry-me") == 0
        assert _claim(connection, "other") == 1
        assert _claim(connection, "retry-me") == 0
        assert rotation_db.get_cursor(connection, profile_id=_PROFILE, rotation_key=_KEY) == 2
        claim = rotation_db.get_item_claim(
            connection,
            profile_id=_PROFILE,
            rotation_key=_KEY,
            item_key="retry-me",
        )
        assert claim is not None
        assert claim.track_index == 0
    finally:
        connection.close()


def test_claim_rolls_back_with_the_caller_transaction(tmp_path: Path) -> None:
    connection, _path = _connection(tmp_path)
    try:
        connection.begin()
        assert (
            rotation_db.claim_track(
                connection,
                profile_id=_PROFILE,
                rotation_key=_KEY,
                track_count=9,
                item_key="rolled-back",
                now=_NOW,
            )
            == 0
        )
        connection.rollback()
        assert rotation_db.get_cursor(connection, profile_id=_PROFILE, rotation_key=_KEY) == 0
        assert (
            rotation_db.get_item_claim(
                connection,
                profile_id=_PROFILE,
                rotation_key=_KEY,
                item_key="rolled-back",
            )
            is None
        )
    finally:
        connection.close()


def test_rotation_survives_a_restart_and_keeps_its_order(tmp_path: Path) -> None:
    connection, path = _connection(tmp_path)
    try:
        assert [_claim(connection, f"first-{index}") for index in range(8)] == list(range(8))
    finally:
        connection.close()

    restored = connect(path)
    try:
        assert rotation_db.get_cursor(restored, profile_id=_PROFILE, rotation_key=_KEY) == 8
        assert _claim(restored, "after-restart") == 8
        assert _claim(restored, "next-cycle") == 0
    finally:
        restored.close()


def test_profiles_and_rotation_keys_have_independent_cursors(tmp_path: Path) -> None:
    connection, _path = _connection(tmp_path)
    try:
        assert _claim(connection, "a-1") == 0
        assert _claim(connection, "a-2") == 1
        assert _claim(connection, "b-1", key="teaser") == 0
        assert _claim(connection, "b-2", key="teaser") == 1
        assert _claim(connection, "c-1", profile="dating/profile_2") == 0
    finally:
        connection.close()


def test_shorter_track_list_wraps_the_cursor(tmp_path: Path) -> None:
    connection, _path = _connection(tmp_path)
    try:
        assert _claim(connection, "one", count=3) == 0
        assert _claim(connection, "two", count=3) == 1
        assert _claim(connection, "three", count=3) == 2
        assert _claim(connection, "four", count=3) == 0
        assert _claim(connection, "five", count=2) == 0
        assert _claim(connection, "six", count=2) == 1
    finally:
        connection.close()


def test_claim_rejects_an_empty_track_list(tmp_path: Path) -> None:
    connection, _path = _connection(tmp_path)
    try:
        with pytest.raises(ValueError, match="track_count"):
            _claim(connection, "broken", count=0)
    finally:
        connection.close()


def test_state_port_exposes_the_rotation_store_only_when_bound(tmp_path: Path) -> None:
    connection, _path = _connection(tmp_path)
    try:
        port = ItemStatePort()
        assert port.audio_rotation is None
        port.bind(connection, [], owner="owner", now=_NOW)
        store = port.audio_rotation
        assert store is not None
        connection.begin()
        assert (
            store.claim(
                profile_id=_PROFILE,
                rotation_key=_KEY,
                track_count=9,
                item_key="port-item",
                now=_NOW,
            )
            == 0
        )
        connection.commit()
        port.release()
        assert port.audio_rotation is None
    finally:
        connection.close()


def test_parallel_workers_never_take_the_same_position(tmp_path: Path) -> None:
    connection, path = _connection(tmp_path)
    connection.close()
    results: list[int] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(3)

    def worker(worker_index: int) -> None:
        try:
            worker_connection = connect(path)
            try:
                barrier.wait(timeout=10)
                for step in range(4):
                    results.append(_claim(worker_connection, f"w{worker_index}-{step}"))
            finally:
                worker_connection.close()
        except BaseException as ex:  # noqa: BLE001 — collected for the main thread
            errors.append(ex)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=10)
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    assert sorted(results) == list(range(8))
