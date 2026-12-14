"""Stock index synchronization with the content directory."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from tests.unit.common.delivery_helpers import touch_mp4, touch_photo

from content_factory.constants import CONTENT_DIR
from content_factory.db.connection import connect
from content_factory.db.manifest import (
    ORIGIN_GENERATION,
    ensure_content,
    purge_expired,
)
from content_factory.services.stock import sync_stock


def _stock_rows(data_dir: Path) -> list[tuple[str, str, str, int, str, str | None, str | None]]:
    with sqlite3.connect(data_dir / "db" / "db.sqlite3") as connection:
        rows = connection.execute(
            """
            SELECT path, language, niche, size, created_at, delivered_at, request_id
            FROM stock_items ORDER BY path
            """
        ).fetchall()
    return [
        (
            str(row[0]),
            str(row[1]),
            str(row[2]),
            int(row[3]),
            str(row[4]),
            None if row[5] is None else str(row[5]),
            None if row[6] is None else str(row[6]),
        )
        for row in rows
    ]


def _stock_types(data_dir: Path) -> list[tuple[str, str]]:
    with sqlite3.connect(data_dir / "db" / "db.sqlite3") as connection:
        rows = connection.execute(
            "SELECT path, content_type FROM stock_items ORDER BY path"
        ).fetchall()
    return [(str(row[0]), str(row[1])) for row in rows]


def _content_ids(data_dir: Path) -> dict[str, str | None]:
    with sqlite3.connect(data_dir / "db" / "db.sqlite3") as connection:
        rows = connection.execute(
            "SELECT path, content_id FROM stock_items ORDER BY path"
        ).fetchall()
    return {str(row[0]): None if row[1] is None else str(row[1]) for row in rows}


def _manifests(data_dir: Path) -> dict[str, tuple[object, ...]]:
    with sqlite3.connect(data_dir / "db" / "db.sqlite3") as connection:
        rows = connection.execute(
            """
            SELECT path, content_id, asset_sha256, profile_id, theme, language,
                   content_type, origin, created_at, expires_at, data
            FROM content_manifest ORDER BY path
            """
        ).fetchall()
    return {str(row[0]): tuple(row[1:]) for row in rows}


def test_sync_stock_stores_relative_paths_and_is_idempotent(tmp_path: Path) -> None:
    dating = touch_mp4(
        tmp_path / CONTENT_DIR / "dating" / "ru" / "dating_profile_1_run_001.mp4",
        b"dating",
    )
    general = touch_mp4(tmp_path / CONTENT_DIR / "general" / "en" / ("b" * 64 + ".mp4"), b"general")

    assert sync_stock(tmp_path) == 2
    rows = _stock_rows(tmp_path)
    assert [row[0] for row in rows] == [
        "content/dating/ru/dating_profile_1_run_001.mp4",
        f"content/general/en/{'b' * 64}.mp4",
    ]
    assert [(row[1], row[2]) for row in rows] == [("ru", "dating"), ("en", "general")]
    assert [row[3] for row in rows] == [len(b"dating"), len(b"general")]
    assert all(row[4] and row[4].endswith("+00:00") for row in rows)
    assert all(row[5] is None and row[6] is None for row in rows)

    assert sync_stock(tmp_path) == 2
    assert _stock_rows(tmp_path) == rows
    assert dating.is_file()
    assert general.is_file()


def test_sync_stock_keeps_delivered_history_when_the_file_disappears(tmp_path: Path) -> None:
    source = touch_mp4(tmp_path / CONTENT_DIR / "general" / "ru" / "a.mp4", b"video")
    assert sync_stock(tmp_path) == 1
    with sqlite3.connect(tmp_path / "db" / "db.sqlite3") as connection:
        connection.execute(
            "UPDATE stock_items SET delivered_at = ?, request_id = ? WHERE path = ?",
            ("2026-05-02T12:00:00+00:00", "request-1", "content/general/ru/a.mp4"),
        )
        connection.commit()
    source.unlink()

    assert sync_stock(tmp_path) == 1
    rows = _stock_rows(tmp_path)
    assert rows[0][5:] == ("2026-05-02T12:00:00+00:00", "request-1")


def test_sync_stock_prunes_undelivered_rows_of_removed_files(tmp_path: Path) -> None:
    source = touch_mp4(tmp_path / CONTENT_DIR / "general" / "ru" / "a.mp4", b"video")
    assert sync_stock(tmp_path) == 1

    source.unlink()

    assert sync_stock(tmp_path) == 0
    assert _stock_rows(tmp_path) == []


def test_sync_stock_skips_unreadable_files_and_logs_a_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    broken = touch_mp4(tmp_path / CONTENT_DIR / "general" / "ru" / "broken.mp4", b"broken")
    healthy = touch_mp4(tmp_path / CONTENT_DIR / "general" / "ru" / "healthy.mp4", b"healthy")
    original_stat = Path.stat

    def _deny_broken(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        if self == broken:
            raise PermissionError("permission denied")
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _deny_broken)

    assert sync_stock(tmp_path) == 1
    assert [row[0] for row in _stock_rows(tmp_path)] == ["content/general/ru/healthy.mp4"]
    assert healthy.is_file()
    records = [record for record in log_records if record["function"] == "_scan"]
    assert [record["level"].name for record in records] == ["WARNING"]
    assert records[0]["extra"]["path"] == str(broken)


def test_sync_stock_without_content_creates_an_empty_index(tmp_path: Path) -> None:
    assert not (tmp_path / "content").exists()
    assert not (tmp_path / "db" / "db.sqlite3").exists()

    assert sync_stock(tmp_path) == 0

    assert (tmp_path / "db" / "db.sqlite3").is_file()
    assert _stock_rows(tmp_path) == []


def test_sync_stock_indexes_videos_and_photos(tmp_path: Path) -> None:
    touch_mp4(tmp_path / CONTENT_DIR / "general" / "ru" / "a.mp4", b"video")
    touch_photo(
        tmp_path / CONTENT_DIR / "dating" / "ru" / "dating_profile_1_post_001.jpg",
        b"photo",
        text="Текст поста",
    )

    assert sync_stock(tmp_path) == 2

    assert _stock_types(tmp_path) == [
        ("content/dating/ru/dating_profile_1_post_001.jpg", "photo"),
        ("content/general/ru/a.mp4", "video"),
    ]


def test_sync_stock_skips_a_photo_with_a_broken_sidecar(
    tmp_path: Path,
    log_records: list[dict[str, Any]],
) -> None:
    directory = tmp_path / CONTENT_DIR / "general" / "ru"
    touch_photo(directory / "broken.jpg")
    sidecar = directory / "broken.json"
    sidecar.write_text("{not json", encoding="utf-8")
    touch_photo(directory / "good.png", text="Текст")

    assert sync_stock(tmp_path) == 1

    assert _stock_types(tmp_path) == [("content/general/ru/good.png", "photo")]
    records = [record for record in log_records if record["function"] == "_sidecar_is_readable"]
    assert [record["level"].name for record in records] == ["WARNING"]
    assert records[0]["extra"]["path"] == str(sidecar)
    assert "{not json" not in records[0]["message"]


def test_sync_stock_creates_one_stable_legacy_manifest_per_file(tmp_path: Path) -> None:
    first = touch_mp4(tmp_path / CONTENT_DIR / "general" / "ru" / "a.mp4", b"same")
    second = touch_mp4(tmp_path / CONTENT_DIR / "general" / "ru" / "b.mp4", b"same")
    touch_photo(tmp_path / CONTENT_DIR / "dating" / "ru" / "photo.jpg", b"photo", text="Текст")

    assert sync_stock(tmp_path) == 3
    ids = _content_ids(tmp_path)
    manifests = _manifests(tmp_path)

    assert ids == {path: manifest[0] for path, manifest in manifests.items()}
    assert ids["content/general/ru/a.mp4"] != ids["content/general/ru/b.mp4"]
    assert UUID(str(ids["content/general/ru/a.mp4"])).version == 4

    video = manifests["content/general/ru/a.mp4"]
    assert video[1] == hashlib.sha256(b"same").hexdigest()
    assert video[2] is None
    assert (video[3], video[4], video[5], video[6]) == (
        "general",
        "ru",
        "video",
        "legacy",
    )
    created = datetime.fromisoformat(str(video[7]))
    expires = datetime.fromisoformat(str(video[8]))
    assert expires - created == timedelta(days=180)
    assert video[9] == '{"legacy":true}'

    photo = manifests["content/dating/ru/photo.jpg"]
    assert (photo[3], photo[4], photo[5]) == ("dating", "ru", "photo")
    assert first.is_file() and second.is_file()

    assert sync_stock(tmp_path) == 3
    assert _content_ids(tmp_path) == ids
    assert _manifests(tmp_path) == manifests


def test_sync_stock_keeps_a_published_manifest_and_its_identity(tmp_path: Path) -> None:
    relative = "content/dating/ru/a.mp4"
    touch_mp4(tmp_path / CONTENT_DIR / "dating" / "ru" / "a.mp4", b"video")
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        manifest = ensure_content(
            connection,
            relative,
            asset_sha256=hashlib.sha256(b"video").hexdigest(),
            profile_id="dating/profile_1",
            profile_type="shorts",
            method="generation",
            theme="dating",
            language="ru",
            content_type="video",
            origin=ORIGIN_GENERATION,
            data={"run_id": "run-1"},
            created_at="2026-05-01T12:00:00+00:00",
        )
        connection.commit()
    finally:
        connection.close()

    assert sync_stock(tmp_path) == 1

    assert _content_ids(tmp_path)[relative] == manifest.content_id
    stored = _manifests(tmp_path)[relative]
    assert stored[0] == manifest.content_id
    assert stored[6] == "generation"
    assert stored[9] == '{"run_id":"run-1"}'


def test_sync_stock_keeps_the_stock_identity_after_a_manifest_purge(
    tmp_path: Path,
) -> None:
    source = touch_mp4(tmp_path / CONTENT_DIR / "general" / "ru" / "old.mp4", b"old")
    old_mtime = (datetime.now(UTC) - timedelta(days=400)).timestamp()
    os.utime(source, (old_mtime, old_mtime))
    before = datetime.now(UTC) - timedelta(seconds=1)
    relative = "content/general/ru/old.mp4"

    assert sync_stock(tmp_path) == 1

    stock_id = _content_ids(tmp_path)[relative]
    manifest = _manifests(tmp_path)[relative]
    assert stock_id == manifest[0]
    created = datetime.fromisoformat(str(manifest[7]))
    assert created >= before
    assert datetime.fromisoformat(str(manifest[8])) - created == timedelta(days=180)

    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        removed = purge_expired(
            connection,
            now=datetime.now(UTC) + timedelta(days=181),
        )
        connection.commit()
    finally:
        connection.close()
    assert removed == 1
    assert _manifests(tmp_path) == {}

    assert sync_stock(tmp_path) == 1

    assert _content_ids(tmp_path)[relative] == stock_id
    recreated = _manifests(tmp_path)[relative]
    assert recreated[0] == stock_id
    recreated_at = datetime.fromisoformat(str(recreated[7]))
    assert recreated_at >= before
    assert datetime.fromisoformat(str(recreated[8])) - recreated_at == timedelta(days=180)


def test_sync_stock_reuses_the_identity_of_an_expired_migrated_manifest(
    tmp_path: Path,
) -> None:
    relative = "content/general/ru/migrated.mp4"
    touch_mp4(tmp_path / CONTENT_DIR / "general" / "ru" / "migrated.mp4", b"migrated")
    stock_id = str(uuid4())
    old = (datetime.now(UTC) - timedelta(days=200)).isoformat()
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        connection.execute(
            """
            INSERT INTO stock_items (
                path, language, niche, content_type, size, created_at, content_id
            ) VALUES (?, 'ru', 'general', 'video', 8, ?, ?)
            """,
            (relative, old, stock_id),
        )
        connection.execute(
            """
            INSERT INTO content_manifest (
                content_id, path, asset_sha256, theme, language, content_type,
                origin, created_at, expires_at, data
            ) VALUES (?, ?, '', 'general', 'ru', 'video', 'legacy', ?, ?, '{"legacy":true}')
            """,
            (stock_id, relative, old, old),
        )
        connection.commit()
        removed = purge_expired(connection, now=datetime.now(UTC))
        connection.commit()
    finally:
        connection.close()
    assert removed == 1
    assert _manifests(tmp_path) == {}

    assert sync_stock(tmp_path) == 1

    assert _content_ids(tmp_path)[relative] == stock_id
    manifest = _manifests(tmp_path)[relative]
    assert manifest[0] == stock_id
    created = datetime.fromisoformat(str(manifest[7]))
    assert created > datetime.fromisoformat(old)
    assert datetime.fromisoformat(str(manifest[8])) - created == timedelta(days=180)
