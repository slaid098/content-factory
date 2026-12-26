"""Text bank storage: migration 0036, cursor, atomic claim and history."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from content_factory.db import text_bank as text_bank_db
from content_factory.db.connection import connect
from content_factory.db.migrations.runner import applied_versions

_NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
_PROFILE = "dating/profile_1"
_BANK = "dating_ru_v1"


def _connection(tmp_path: Path) -> tuple[Any, Path]:
    path = tmp_path / "data" / "db" / "db.sqlite3"
    return connect(path), path


def _row(index: int, text: str | None = None) -> text_bank_db.NewBankText:
    return text_bank_db.NewBankText(
        source_id=f"s{index}",
        text=text or f"Текст номер {index}",
        text_key=f"key-{index}",
        batch_id="bank:0:3",
        retried=False,
    )


def _enqueue(connection: Any, *rows: text_bank_db.NewBankText) -> int:
    stored = 0
    for row in rows:
        if text_bank_db.enqueue_text(
            connection,
            profile_id=_PROFILE,
            bank_id=_BANK,
            row=row,
            now=_NOW,
        ):
            stored += 1
    return stored


def test_migration_0036_creates_the_tables_and_is_idempotent(tmp_path: Path) -> None:
    connection, _path = _connection(tmp_path)
    try:
        assert "0036" in applied_versions(connection)
        assert connection.has_table("profile_text_bank")
        assert connection.has_table("profile_text_bank_texts")
        assert connection.columns("profile_text_bank") == {
            "profile_id",
            "bank_id",
            "cursor_index",
            "updated_at",
        }
        assert connection.columns("profile_text_bank_texts") == {
            "text_id",
            "profile_id",
            "bank_id",
            "source_id",
            "text",
            "text_key",
            "status",
            "item_key",
            "batch_id",
            "retried",
            "created_at",
            "used_at",
        }
        indexes = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        migration = importlib.import_module("content_factory.db.migrations.0036_profile_text_bank")
        migration.apply(connection)
        migration.apply(connection)
    finally:
        connection.close()
    assert {
        "idx_profile_text_bank_texts_key",
        "idx_profile_text_bank_texts_item",
        "idx_profile_text_bank_texts_queue",
    } <= indexes


def test_cursor_and_history_survive_a_restart(tmp_path: Path) -> None:
    connection, path = _connection(tmp_path)
    try:
        assert text_bank_db.get_cursor(connection, profile_id=_PROFILE, bank_id=_BANK) == 0
        text_bank_db.set_cursor(
            connection,
            profile_id=_PROFILE,
            bank_id=_BANK,
            cursor=7,
            now=_NOW,
        )
        assert _enqueue(connection, _row(1), _row(2)) == 2
        connection.commit()
    finally:
        connection.close()

    restored = connect(path)
    try:
        assert text_bank_db.get_cursor(restored, profile_id=_PROFILE, bank_id=_BANK) == 7
        assert text_bank_db.recent_texts(restored, profile_id=_PROFILE, window=30) == [
            "Текст номер 2",
            "Текст номер 1",
        ]
        assert text_bank_db.count_ready(restored, profile_id=_PROFILE) == 2
    finally:
        restored.close()


def test_set_cursor_replaces_the_stored_value(tmp_path: Path) -> None:
    connection, _path = _connection(tmp_path)
    try:
        for value in (2, 5):
            text_bank_db.set_cursor(
                connection,
                profile_id=_PROFILE,
                bank_id=_BANK,
                cursor=value,
                now=_NOW,
            )
        connection.commit()
        assert text_bank_db.get_cursor(connection, profile_id=_PROFILE, bank_id=_BANK) == 5
    finally:
        connection.close()


def test_enqueue_ignores_a_known_text(tmp_path: Path) -> None:
    connection, _path = _connection(tmp_path)
    try:
        assert _enqueue(connection, _row(1)) == 1
        duplicate = text_bank_db.NewBankText(
            source_id="s9",
            text="другой текст",
            text_key="key-1",
            batch_id="other:3:3",
            retried=True,
        )
        assert _enqueue(connection, duplicate) == 0
        connection.commit()
        rows = text_bank_db.list_texts(connection, profile_id=_PROFILE)
        assert [row.source_id for row in rows] == ["s1"]
    finally:
        connection.close()


def test_claim_is_atomic_and_idempotent_per_item(tmp_path: Path) -> None:
    connection, path = _connection(tmp_path)
    other = connect(path)
    try:
        assert _enqueue(connection, _row(1), _row(2), _row(3)) == 3
        connection.commit()

        first = text_bank_db.claim_text(
            connection, profile_id=_PROFILE, item_key="item-1", now=_NOW
        )
        assert first is not None
        connection.commit()
        same = text_bank_db.claim_text(other, profile_id=_PROFILE, item_key="item-1", now=_NOW)
        assert same is not None
        other.commit()
        assert same.text_id == first.text_id

        second = text_bank_db.claim_text(other, profile_id=_PROFILE, item_key="item-2", now=_NOW)
        assert second is not None
        other.commit()
        assert second.text_id != first.text_id
        assert (second.source_id, first.source_id) == ("s2", "s1")
        assert text_bank_db.count_ready(connection, profile_id=_PROFILE) == 1
        used = text_bank_db.list_texts(connection, profile_id=_PROFILE)
        assert [row.item_key for row in used] == ["item-1", "item-2", None]
    finally:
        other.close()
        connection.close()


def test_claim_returns_none_for_an_empty_queue(tmp_path: Path) -> None:
    connection, _path = _connection(tmp_path)
    try:
        assert (
            text_bank_db.claim_text(connection, profile_id=_PROFILE, item_key="item-1", now=_NOW)
            is None
        )
        connection.rollback()
        assert text_bank_db.count_ready(connection, profile_id=_PROFILE) == 0
    finally:
        connection.close()


def test_recent_texts_returns_only_the_newest_window(tmp_path: Path) -> None:
    connection, _path = _connection(tmp_path)
    try:
        rows = [_row(index, text=f"текст {index}") for index in range(1, 36)]
        assert _enqueue(connection, *rows) == 35
        connection.commit()
        window = text_bank_db.recent_texts(connection, profile_id=_PROFILE, window=30)
        assert window == [f"текст {index}" for index in range(35, 5, -1)]
    finally:
        connection.close()


def test_profile_scoped_state_is_isolated(tmp_path: Path) -> None:
    connection, _path = _connection(tmp_path)
    try:
        assert _enqueue(connection, _row(1)) == 1
        connection.commit()
        assert text_bank_db.get_cursor(connection, profile_id="other/profile_2", bank_id=_BANK) == 0
        assert text_bank_db.count_ready(connection, profile_id="other/profile_2") == 0
        assert text_bank_db.count_ready(connection, profile_id=_PROFILE) == 1
    finally:
        connection.close()
