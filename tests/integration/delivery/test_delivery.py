from __future__ import annotations

import io
import json
import os
import random
import sqlite3
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from PIL import Image, ImageFont
from tests.unit.common.delivery_helpers import (
    REQUEST_ID,
    add_downloaded_video,
    add_title,
    touch_mp4,
    touch_photo,
)
from tests.unit.common.profile_helpers import add_profile, add_profile_video
from tests.unit.generator.helpers import make_profile, seed_text_profile

from content_factory.config.settings import GeneratorSettings
from content_factory.constants import ARCHIVE_DIR, CONTENT_DIR
from content_factory.db.connection import connect
from content_factory.db.stock import upsert_uniqueization
from content_factory.db.video_meta import load_video_meta
from content_factory.exceptions import DeliveryError, ProfileError
from content_factory.schemas.content.delivery import ContentType, DeliveryAsset, DeliveryJobInfo
from content_factory.schemas.content.video import VideoMeta
from content_factory.schemas.generator.pipeline import ArtifactKind, Layer, PipelineContext
from content_factory.schemas.stock.uniqueization import StockUniqueization
from content_factory.services.delivery import service as delivery_service
from content_factory.services.delivery.archives import (
    find_archive,
    list_archives,
    resolve_archive,
)
from content_factory.services.delivery.service import (
    _build_archive,
    cleanup_expired_archives,
    count_archive_files,
    deliver,
)
from content_factory.services.delivery.sidecars import save_job
from content_factory.services.delivery.topics import collect_topics
from content_factory.services.generator import load_profile, postprocess
from content_factory.services.production.card import CardProducer
from content_factory.services.stock import stock_files

_MOMENT = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)


def _archive_path(data_dir: Path, language: str = "ru") -> Path:
    return data_dir / ARCHIVE_DIR / language / f"{REQUEST_ID}.zip"


def _touch_archive(
    data_dir: Path,
    *,
    language: str = "ru",
    request_id: UUID = REQUEST_ID,
    data: bytes = b"zip",
    created_at: datetime = _MOMENT,
) -> Path:
    path = data_dir / ARCHIVE_DIR / language / f"{request_id}.zip"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (created_at.timestamp(), created_at.timestamp()))
    return path


def _zip_entries(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.namelist()


def _sidecar(
    data_dir: Path,
    *,
    status: str,
    created_at: datetime = _MOMENT,
    expires_at: datetime | None = None,
    size: int = 0,
    files: int = 0,
    url: str | None = None,
    error: str | None = None,
    language: str = "ru",
    request_id: UUID = REQUEST_ID,
    profile: str | None = None,
) -> DeliveryJobInfo:
    job = DeliveryJobInfo(
        request_id=request_id,
        language=language,
        status=status,  # type: ignore[arg-type]
        created_at=created_at,
        expires_at=expires_at or created_at + timedelta(hours=24),
        size=size,
        files=files,
        url=url,
        error=error,
        profile=profile,
    )
    save_job(data_dir, job)
    return job


def _zip_title(data: bytes, entry: str = "001.json") -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return str(json.loads(archive.read(entry))["title"])


def _zip_sidecar(data: bytes, entry: str = "001.json") -> dict[str, object]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return dict(json.loads(archive.read(entry)))


def _zip_bytes(data: bytes, entry: str) -> bytes:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read(entry)


def _stock_paths(data_dir: Path) -> list[str]:
    with sqlite3.connect(data_dir / "db" / "db.sqlite3") as connection:
        rows = connection.execute("SELECT path FROM stock_items ORDER BY path").fetchall()
    return [str(row[0]) for row in rows]


def _stock_delivery(data_dir: Path, path: str) -> tuple[str | None, str | None]:
    with sqlite3.connect(data_dir / "db" / "db.sqlite3") as connection:
        row = connection.execute(
            "SELECT delivered_at, request_id FROM stock_items WHERE path = ?",
            (path,),
        ).fetchone()
    assert row is not None
    return (None if row[0] is None else str(row[0]), None if row[1] is None else str(row[1]))


def _asset_id(data_dir: Path, path: str) -> str:
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        row = connection.execute(
            "SELECT asset_id FROM content_manifest WHERE path = ?",
            (path,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return str(row["asset_id"])


def _add_uniqueization(
    data_dir: Path,
    path: Path,
    *,
    copy_id: str = "a" * 64,
    copy_index: int = 1,
) -> StockUniqueization:
    item = StockUniqueization(
        path=path.relative_to(data_dir).as_posix(),
        copy_id=copy_id,
        source_sha256="b" * 64,
        copy_index=copy_index,
        copy_sha256="c" * 64,
        engine_version="0.2.0",
        recipe_version="recipe-1",
        seed=17,
        effects=[{"name": "grain", "opacity": 0.1}],
        qc={"passed": True, "checks": {"frames": 12}},
        created_at="2026-05-01T00:00:00+00:00",
    )
    connection = connect(data_dir / "db" / "db.sqlite3")
    try:
        upsert_uniqueization(connection, item)
        connection.commit()
    finally:
        connection.close()
    return item


def test_deliver_builds_zip_with_stored_titles_and_removes_sources(
    tmp_path: Path,
    log_records: list[dict[str, Any]],
) -> None:
    first_hash = "a" * 64
    second_hash = "b" * 64
    first = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{first_hash}.mp4", b"first")
    second = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{second_hash}.mp4", b"second")
    add_title(tmp_path / "db" / "db.sqlite3", first_hash, "Первое название")
    add_title(tmp_path / "db" / "db.sqlite3", second_hash, "Второе название")

    archive = deliver(tmp_path, "ru", 10, REQUEST_ID, retention_hours=24)

    assert archive == _archive_path(tmp_path)
    assert archive is not None
    data = archive.read_bytes()
    assert sorted(_zip_entries(data)) == ["001.json", "001.mp4", "002.json", "002.mp4"]
    assert _zip_bytes(data, "001.mp4") == b"first"
    assert _zip_bytes(data, "002.mp4") == b"second"
    assert _zip_title(data) == "Первое название"
    assert _zip_title(data, "002.json") == "Второе название"
    assert not first.exists()
    assert not second.exists()
    assert [record for record in log_records if record["function"] == "_remove_stale"] == []
    assert all("Просроченный архив отсутствует" not in record["message"] for record in log_records)


def test_deliver_general_skips_other_niches_and_keeps_their_files(tmp_path: Path) -> None:
    general_hash = "a" * 64
    dating_hash = "b" * 64
    flat_hash = "c" * 64
    general = touch_mp4(
        tmp_path / CONTENT_DIR / "general" / "ru" / f"{general_hash}.mp4", b"general"
    )
    dating = touch_mp4(tmp_path / CONTENT_DIR / "dating" / "ru" / f"{dating_hash}.mp4", b"dating")
    flat = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{flat_hash}.mp4", b"flat")
    add_title(tmp_path / "db" / "db.sqlite3", general_hash, "Название поставщика")
    add_title(tmp_path / "db" / "db.sqlite3", dating_hash, "Название генератора")
    add_title(tmp_path / "db" / "db.sqlite3", flat_hash, "Плоское название")

    archive = deliver(tmp_path, "ru", 10, REQUEST_ID, retention_hours=24)

    assert archive is not None
    data = archive.read_bytes()
    assert sorted(_zip_entries(data)) == ["001.json", "001.mp4", "002.json", "002.mp4"]
    assert _zip_bytes(data, "001.mp4") == b"general"
    assert _zip_bytes(data, "002.mp4") == b"flat"
    assert _zip_title(data) == "Название поставщика"
    assert not general.exists()
    assert dating.is_file()
    assert not flat.exists()


def test_general_delivery_skips_profile_stock_of_same_language(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    general_hash = "a" * 64
    general = touch_mp4(
        tmp_path / CONTENT_DIR / "general" / "ru" / f"{general_hash}.mp4", b"general"
    )
    profile = add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
        data=b"profile",
    )
    add_title(tmp_path / "db" / "db.sqlite3", general_hash, "Общее название")
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_1_run_001", "Профильное название")

    archive = deliver(tmp_path, "ru", 10, REQUEST_ID, retention_hours=24)

    assert archive is not None
    data = archive.read_bytes()
    assert _zip_entries(data) == ["001.mp4", "001.json"]
    assert _zip_bytes(data, "001.mp4") == b"general"
    assert _zip_title(data) == "Общее название"
    assert not general.exists()
    assert profile.is_file()
    assert _stock_delivery(tmp_path, profile.relative_to(tmp_path).as_posix()) == (None, None)


def test_profile_delivery_skips_general_stock_of_same_language(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    general_hash = "a" * 64
    general = touch_mp4(
        tmp_path / CONTENT_DIR / "general" / "ru" / f"{general_hash}.mp4", b"general"
    )
    profile = add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
        data=b"profile",
    )
    add_title(tmp_path / "db" / "db.sqlite3", general_hash, "Общее название")
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_1_run_001", "Профильное название")

    archive = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        retention_hours=24,
    )

    assert archive is not None
    data = archive.read_bytes()
    assert _zip_entries(data) == ["001.mp4", "001.json"]
    assert _zip_bytes(data, "001.mp4") == b"profile"
    assert _zip_title(data) == "Профильное название"
    assert not profile.exists()
    assert general.is_file()
    assert _stock_delivery(tmp_path, general.relative_to(tmp_path).as_posix()) == (None, None)


def test_deliver_returns_none_for_untitled_stock_and_keeps_file(tmp_path: Path) -> None:
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"))

    assert deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24) is None
    assert source.is_file()
    assert not _archive_path(tmp_path).exists()


def test_deliver_selects_only_titled_files_from_mixed_stock(tmp_path: Path) -> None:
    first_hash = "a" * 64
    second_hash = "b" * 64
    first = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{first_hash}.mp4", b"first")
    second = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{second_hash}.mp4", b"second")
    untitled = [
        touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{sha256}.mp4")
        for sha256 in ("c" * 64, "d" * 64, "e" * 64)
    ]
    add_title(tmp_path / "db" / "db.sqlite3", first_hash, "Первое название")
    add_title(tmp_path / "db" / "db.sqlite3", second_hash, "Второе название")

    archive = deliver(tmp_path, "ru", 10, REQUEST_ID, retention_hours=24)

    assert archive is not None
    data = archive.read_bytes()
    assert sorted(_zip_entries(data)) == ["001.json", "001.mp4", "002.json", "002.mp4"]
    assert _zip_bytes(data, "001.mp4") == b"first"
    assert _zip_bytes(data, "002.mp4") == b"second"
    assert not first.exists()
    assert not second.exists()
    assert all(path.is_file() for path in untitled)


def test_delivery_skips_a_record_without_a_content_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    missing_hash = "a" * 64
    valid_hash = "b" * 64
    missing = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{missing_hash}.mp4", b"missing")
    valid = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{valid_hash}.mp4", b"valid")
    add_title(tmp_path / "db" / "db.sqlite3", missing_hash, "Без манифеста")
    add_title(tmp_path / "db" / "db.sqlite3", valid_hash, "С манифестом")
    original_sync = delivery_service.sync_stock

    def _sync_then_drop_manifest(data_dir: Path) -> int:
        count = original_sync(data_dir)
        connection = connect(data_dir / "db" / "db.sqlite3")
        try:
            connection.execute(
                "DELETE FROM content_manifest WHERE path = ?",
                (f"content/ru/{missing_hash}.mp4",),
            )
            connection.commit()
        finally:
            connection.close()
        return count

    monkeypatch.setattr(delivery_service, "sync_stock", _sync_then_drop_manifest)

    archive = deliver(tmp_path, "ru", 10, REQUEST_ID, retention_hours=24)

    assert archive is not None
    data = archive.read_bytes()
    assert _zip_entries(data) == ["001.mp4", "001.json"]
    assert _zip_bytes(data, "001.mp4") == b"valid"
    assert not valid.exists()
    assert missing.is_file()
    errors = [record for record in log_records if record["function"] == "_with_manifest"]
    assert [record["level"].name for record in errors] == ["ERROR"]
    assert errors[0]["extra"]["path"] == f"content/ru/{missing_hash}.mp4"


def test_deliver_writes_stored_title_without_normalization(tmp_path: Path) -> None:
    sha256 = "a" * 64
    title = "  Тихий   вечер #рек  " + "я" * 100
    touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{sha256}.mp4")
    add_title(tmp_path / "db" / "db.sqlite3", sha256, title)

    archive = deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24)

    assert archive is not None
    assert _zip_title(archive.read_bytes()) == title


def test_deliver_creates_stock_index_without_database(tmp_path: Path) -> None:
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"))

    assert deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24) is None
    assert source.is_file()
    assert (tmp_path / "db" / "db.sqlite3").is_file()


def test_deliver_returns_none_without_titles_table(tmp_path: Path) -> None:
    sha256 = "a" * 64
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{sha256}.mp4")
    add_downloaded_video(tmp_path / "db" / "db.sqlite3", sha256, "Описание без названия")

    assert deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24) is None
    assert source.is_file()


def test_fixed_profile_delivers_without_titles_table(tmp_path: Path) -> None:
    add_profile(
        tmp_path,
        "dating",
        "profile_1",
        delivery={"title": {"mode": "fixed", "value": "Название профиля"}},
    )
    source = add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
    )

    archive = deliver(
        tmp_path,
        "ru",
        1,
        REQUEST_ID,
        profile="dating/profile_1",
        retention_hours=24,
    )

    assert archive is not None
    assert _zip_sidecar(archive.read_bytes())["title"] == "Название профиля"
    assert not source.exists()


def test_deliver_returns_none_with_broken_database(tmp_path: Path) -> None:
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"))
    db_path = tmp_path / "db" / "db.sqlite3"
    db_path.parent.mkdir(parents=True)
    db_path.write_bytes(b"not a database")

    assert deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24) is None
    assert source.is_file()


def test_deliver_skips_empty_title(tmp_path: Path) -> None:
    sha256 = "a" * 64
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{sha256}.mp4")
    add_title(tmp_path / "db" / "db.sqlite3", sha256, "", norm="empty-title")

    assert deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24) is None
    assert source.is_file()


def test_deliver_skips_whitespace_only_title(tmp_path: Path) -> None:
    sha256 = "a" * 64
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{sha256}.mp4")
    add_title(tmp_path / "db" / "db.sqlite3", sha256, " \t\n ", norm="whitespace-title")

    assert deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24) is None
    assert source.is_file()
    assert not _archive_path(tmp_path).exists()
    assert not (tmp_path / ARCHIVE_DIR / "ru").exists()


def test_deliver_after_title_is_added(tmp_path: Path) -> None:
    sha256 = "a" * 64
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{sha256}.mp4")

    assert deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24) is None
    assert source.is_file()
    add_title(tmp_path / "db" / "db.sqlite3", sha256, "Название после прогона")

    archive = deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24)

    assert archive is not None
    data = archive.read_bytes()
    assert _zip_entries(data) == ["001.mp4", "001.json"]
    assert _zip_title(data) == "Название после прогона"
    assert not source.exists()


def test_deliver_returns_none_without_mp4(tmp_path: Path) -> None:
    assert deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24) is None
    assert not (tmp_path / ARCHIVE_DIR / "ru").exists()


def test_deliver_returns_existing_archive_and_keeps_new_stock(tmp_path: Path) -> None:
    directory = tmp_path / CONTENT_DIR / "ru"
    touch_mp4(directory / "a.mp4", b"old")
    add_title(tmp_path / "db" / "db.sqlite3", "a", "Старое название")
    first = deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24)
    assert first is not None
    original = first.read_bytes()
    touch_mp4(directory / "0.mp4", b"new")
    touch_mp4(directory / "b.mp4", b"other")
    add_title(tmp_path / "db" / "db.sqlite3", "0", "Новое название")
    add_title(tmp_path / "db" / "db.sqlite3", "b", "Третье название")

    second = deliver(tmp_path, "ru", 2, REQUEST_ID, retention_hours=24)

    assert second == first
    assert second.read_bytes() == original
    assert (directory / "0.mp4").is_file()
    assert (directory / "b.mp4").is_file()
    assert _stock_paths(tmp_path) == ["content/ru/a.mp4"]


def test_deliver_marks_stock_rows_delivered_with_request_id(tmp_path: Path) -> None:
    sha256 = "a" * 64
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{sha256}.mp4", b"video")
    add_title(tmp_path / "db" / "db.sqlite3", sha256, "Название выданного видео")

    archive = deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24)

    assert archive is not None
    relative = f"content/ru/{sha256}.mp4"
    delivered_at, request_id = _stock_delivery(tmp_path, relative)
    assert delivered_at is not None
    assert request_id == str(REQUEST_ID)
    assert not source.exists()


def test_deliver_skips_file_removed_after_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    sha256 = "a" * 64
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{sha256}.mp4", b"video")
    add_title(tmp_path / "db" / "db.sqlite3", sha256, "Название исчезнувшего видео")
    original_sync = delivery_service.sync_stock

    def _sync_then_remove(data_dir: Path) -> int:
        count = original_sync(data_dir)
        source.unlink()
        return count

    monkeypatch.setattr(delivery_service, "sync_stock", _sync_then_remove)

    assert deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24) is None
    assert not _archive_path(tmp_path).exists()
    records = [record for record in log_records if record["function"] == "_available_sources"]
    assert [record["level"].name for record in records] == ["WARNING"]
    assert records[0]["extra"] == {
        "path": f"content/ru/{sha256}.mp4",
        "language": "ru",
    }


def test_delivered_row_is_not_offered_again_when_file_survives(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sha256 = "a" * 64
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{sha256}.mp4", b"video")
    add_title(tmp_path / "db" / "db.sqlite3", sha256, "Название оставшегося файла")
    original_unlink = Path.unlink

    def _deny_mp4(self: Path, *args: object, **kwargs: object) -> None:
        if self.suffix == ".mp4":
            raise OSError("permission denied")
        original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _deny_mp4)

    first = deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24)
    assert first is not None
    assert source.is_file()
    original_unlink(first)

    assert deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24) is None
    assert source.is_file()


def test_deliver_rebuilds_expired_archive(tmp_path: Path) -> None:
    directory = tmp_path / CONTENT_DIR / "ru"
    touch_mp4(directory / "a.mp4", b"old")
    add_title(tmp_path / "db" / "db.sqlite3", "a", "Старое название")
    archive = deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24, now=_MOMENT)
    assert archive is not None
    old = _MOMENT - timedelta(hours=25)
    os.utime(archive, (old.timestamp(), old.timestamp()))
    touch_mp4(directory / "new.mp4", b"new")
    add_title(tmp_path / "db" / "db.sqlite3", "new", "Новое название")

    rebuilt = deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24, now=_MOMENT)

    assert rebuilt == archive
    data = rebuilt.read_bytes()
    assert _zip_bytes(data, "001.mp4") == b"new"
    assert not (directory / "new.mp4").exists()


def test_rebuild_expired_archive_replaces_the_delivery_snapshot(tmp_path: Path) -> None:
    directory = tmp_path / CONTENT_DIR / "ru"
    touch_mp4(directory / "a.mp4", b"old")
    add_title(tmp_path / "db" / "db.sqlite3", "a", "Старое название")
    archive = deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24, now=_MOMENT)
    assert archive is not None
    old_path = f"{CONTENT_DIR}/ru/a.mp4"
    old_asset_id = _asset_id(tmp_path, old_path)
    assert _zip_sidecar(archive.read_bytes())["asset_id"] == old_asset_id

    old = _MOMENT - timedelta(hours=25)
    os.utime(archive, (old.timestamp(), old.timestamp()))
    touch_mp4(directory / "new.mp4", b"new")
    add_title(tmp_path / "db" / "db.sqlite3", "new", "Новое название")

    rebuilt = deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24, now=_MOMENT)

    assert rebuilt == archive
    new_path = f"{CONTENT_DIR}/ru/new.mp4"
    new_asset_id = _asset_id(tmp_path, new_path)
    assert new_asset_id != old_asset_id
    assert _zip_sidecar(rebuilt.read_bytes()) == {
        "asset_id": new_asset_id,
        "title": "Новое название",
        "hashtags": [],
    }
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        rows = connection.execute(
            """
            SELECT asset_id, entry, path, title
            FROM delivery_manifest
            WHERE request_id = ?
            """,
            (str(REQUEST_ID),),
        ).fetchall()
    finally:
        connection.close()
    assert [(row["asset_id"], row["entry"], row["path"], row["title"]) for row in rows] == [
        (new_asset_id, 1, new_path, "Новое название")
    ]


def test_deliver_discards_tmp_and_keeps_sources_on_build_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / "a.mp4")
    add_title(tmp_path / "db" / "db.sqlite3", "a", "Название для ошибки")

    def _fail(self: zipfile.ZipFile, *args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(zipfile.ZipFile, "write", _fail)

    with pytest.raises(DeliveryError):
        deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24)

    assert source.is_file()
    archive_dir = tmp_path / ARCHIVE_DIR / "ru"
    assert list(archive_dir.glob("*.tmp")) == []


def test_build_archive_packs_an_asset_with_a_null_title(tmp_path: Path) -> None:
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"))
    archive_path = _archive_path(tmp_path)
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    asset = DeliveryAsset(
        path=source,
        relative=source.relative_to(tmp_path).as_posix(),
        asset_id="11111111-1111-4111-8111-111111111111",
        asset_sha256="",
        language="ru",
        content_type=ContentType.VIDEO,
        profile_id=None,
        title=None,
        hashtags=(),
        text=None,
        uniqueization=None,
    )

    _build_archive(archive_path, [asset])

    data = archive_path.read_bytes()
    assert _zip_entries(data) == ["001.mp4", "001.json"]
    assert _zip_sidecar(data) == {
        "asset_id": "11111111-1111-4111-8111-111111111111",
        "title": None,
        "hashtags": [],
    }
    assert source.is_file()
    assert not archive_path.with_suffix(".tmp").exists()


def test_deliver_returns_archive_when_source_unlink_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / "a.mp4")
    add_title(tmp_path / "db" / "db.sqlite3", "a", "Название без удаления")
    original_unlink = Path.unlink

    def _deny_mp4(self: Path, *args: object, **kwargs: object) -> None:
        if self.suffix == ".mp4":
            raise OSError("permission denied")
        original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _deny_mp4)

    archive = deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24)

    assert archive is not None
    assert archive.is_file()
    assert source.is_file()


def test_cleanup_removes_expired_archives_and_keeps_fresh(tmp_path: Path) -> None:
    directory = tmp_path / ARCHIVE_DIR / "ru"
    directory.mkdir(parents=True)
    old = directory / "old.zip"
    fresh = directory / "fresh.zip"
    old.write_bytes(b"old")
    fresh.write_bytes(b"fresh")
    stale = (_MOMENT - timedelta(hours=25)).timestamp()
    os.utime(old, (stale, stale))

    removed = cleanup_expired_archives(tmp_path, 24, now=_MOMENT)

    assert removed == 1
    assert not old.exists()
    assert fresh.is_file()


def test_cleanup_ignores_non_zip_files(tmp_path: Path) -> None:
    directory = tmp_path / ARCHIVE_DIR / "ru"
    directory.mkdir(parents=True)
    notes = directory / "notes.txt"
    notes.write_text("keep", encoding="utf-8")
    stale = (_MOMENT - timedelta(hours=25)).timestamp()
    os.utime(notes, (stale, stale))

    assert cleanup_expired_archives(tmp_path, 24, now=_MOMENT) == 0
    assert notes.is_file()


def test_cleanup_without_archive_directory_returns_zero(tmp_path: Path) -> None:
    assert cleanup_expired_archives(tmp_path, 24, now=_MOMENT) == 0


def test_cleanup_logs_unlink_error_and_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = tmp_path / ARCHIVE_DIR / "ru"
    directory.mkdir(parents=True)
    broken = directory / "broken.zip"
    expired = directory / "expired.zip"
    broken.write_bytes(b"broken")
    expired.write_bytes(b"expired")
    stale = (_MOMENT - timedelta(hours=25)).timestamp()
    os.utime(broken, (stale, stale))
    os.utime(expired, (stale, stale))
    original_unlink = Path.unlink

    def _deny_broken(self: Path, *args: object, **kwargs: object) -> None:
        if self.name == "broken.zip":
            raise OSError("permission denied")
        original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _deny_broken)

    removed = cleanup_expired_archives(tmp_path, 24, now=_MOMENT)

    assert removed == 1
    assert broken.is_file()
    assert not expired.exists()


def test_cleanup_logs_archive_directory_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive_root = tmp_path / ARCHIVE_DIR
    archive_root.mkdir()
    original_iterdir = Path.iterdir

    def _deny_archive(self: Path) -> object:
        if self == archive_root:
            raise PermissionError("permission denied")
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _deny_archive)

    assert cleanup_expired_archives(tmp_path, 24, now=_MOMENT) == 0


def test_cleanup_logs_language_directory_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = tmp_path / ARCHIVE_DIR / "ru"
    directory.mkdir(parents=True)
    original_glob = Path.glob

    def _deny_language(self: Path, pattern: str) -> object:
        if self == directory:
            raise PermissionError("permission denied")
        return original_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", _deny_language)

    assert cleanup_expired_archives(tmp_path, 24, now=_MOMENT) == 0


def test_cleanup_skips_archive_removed_by_race(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    directory = tmp_path / ARCHIVE_DIR / "ru"
    directory.mkdir(parents=True)
    archive = directory / "gone.zip"
    archive.write_bytes(b"gone")
    original_stat = Path.stat

    def _missing_stat(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        if self == archive:
            raise FileNotFoundError(self)
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _missing_stat)

    assert cleanup_expired_archives(tmp_path, 24, now=_MOMENT) == 0
    records = [record for record in log_records if record["function"] == "_cleanup_zip_files"]
    assert [record["level"].name for record in records] == ["DEBUG"]
    assert records[0]["message"] == "Архив уже удалён другим процессом gone.zip"
    assert records[0]["extra"] == {"path": str(archive), "request_id": "gone"}


def test_cleanup_skips_sidecar_removed_by_race(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    _sidecar(
        tmp_path,
        status="ready_local",
        created_at=_MOMENT - timedelta(hours=25),
        expires_at=_MOMENT - timedelta(hours=1),
    )
    sidecar = tmp_path / ARCHIVE_DIR / "ru" / f"{REQUEST_ID}.json"
    original_unlink = Path.unlink

    def _missing_unlink(self: Path, *args: object, **kwargs: object) -> None:
        if self == sidecar:
            raise FileNotFoundError(self)
        original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _missing_unlink)

    assert cleanup_expired_archives(tmp_path, 24, now=_MOMENT) == 0
    records = [record for record in log_records if record["function"] == "_cleanup_sidecars"]
    assert [record["level"].name for record in records] == ["DEBUG"]
    assert records[0]["message"] == (f"Sidecar уже удалён другим процессом {REQUEST_ID}.json")
    assert records[0]["extra"] == {"path": str(sidecar), "request_id": str(REQUEST_ID)}


def test_load_video_meta_maps_description_and_query(tmp_path: Path) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    add_downloaded_video(db_path, "a" * 64, "Описание", query="курятник")

    meta = load_video_meta(db_path, ["a" * 64, "missing"])

    assert meta == {"a" * 64: VideoMeta(description="Описание", query="курятник")}


def test_load_video_meta_selects_only_requested_hashes(tmp_path: Path) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    add_downloaded_video(db_path, "a" * 64, "Первое", query="курятник")
    add_downloaded_video(db_path, "b" * 64, "Второе", query="заправка")
    add_downloaded_video(db_path, "c" * 64, "Третье", query="исторический")

    meta = load_video_meta(db_path, ["a" * 64, "c" * 64, "missing"])

    assert meta == {
        "a" * 64: VideoMeta(description="Первое", query="курятник"),
        "c" * 64: VideoMeta(description="Третье", query="исторический"),
    }


def test_load_video_meta_returns_empty_without_database(tmp_path: Path) -> None:
    assert load_video_meta(tmp_path / "db" / "missing.sqlite3", ["a" * 64]) == {}


def test_load_video_meta_returns_empty_on_broken_database(tmp_path: Path) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    db_path.parent.mkdir(parents=True)
    db_path.write_bytes(b"not a database")

    assert load_video_meta(db_path, ["a" * 64]) == {}


def test_collect_topics_counts_by_query_and_unclassified(tmp_path: Path) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    directory = tmp_path / CONTENT_DIR / "ru"
    for sha256, query in (
        ("a" * 64, "курятник"),
        ("b" * 64, "курятник"),
        ("c" * 64, "заправка"),
        ("d" * 64, ""),
    ):
        touch_mp4(directory / f"{sha256}.mp4")
        add_downloaded_video(db_path, sha256, "Описание", query=query)
    touch_mp4(directory / ("e" * 64 + ".mp4"))

    result = collect_topics(tmp_path, "ru")

    assert result.language == "ru"
    assert [(topic.query, topic.count) for topic in result.topics] == [
        ("заправка", 1),
        ("курятник", 2),
    ]
    assert result.unclassified == 2


def test_collect_topics_counts_files_across_niches(tmp_path: Path) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    hashes = {"general": "a" * 64, "dating": "b" * 64, "flat": "c" * 64}
    touch_mp4(tmp_path / CONTENT_DIR / "general" / "ru" / f"{hashes['general']}.mp4")
    touch_mp4(tmp_path / CONTENT_DIR / "dating" / "ru" / f"{hashes['dating']}.mp4")
    touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{hashes['flat']}.mp4")
    add_downloaded_video(db_path, hashes["general"], "Описание", query="курятник")
    add_downloaded_video(db_path, hashes["dating"], "Описание", query="курятник")
    add_downloaded_video(db_path, hashes["flat"], "Описание", query="заправка")

    result = collect_topics(tmp_path, "ru")

    assert [(topic.query, topic.count) for topic in result.topics] == [
        ("заправка", 1),
        ("курятник", 2),
    ]
    assert result.unclassified == 0


def test_collect_topics_without_language_directory_returns_empty(tmp_path: Path) -> None:
    result = collect_topics(tmp_path, "ru")

    assert result.topics == ()
    assert result.unclassified == 0


def test_collect_topics_with_broken_database_classifies_everything(tmp_path: Path) -> None:
    touch_mp4(tmp_path / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"))
    db_path = tmp_path / "db" / "db.sqlite3"
    db_path.parent.mkdir(parents=True)
    db_path.write_bytes(b"not a database")

    result = collect_topics(tmp_path, "ru")

    assert result.topics == ()
    assert result.unclassified == 1


def test_deliver_with_query_keeps_other_topics_in_stock(tmp_path: Path) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    first_hash = "a" * 64
    second_hash = "b" * 64
    other_hash = "c" * 64
    first = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{first_hash}.mp4", b"first")
    second = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{second_hash}.mp4", b"second")
    other = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{other_hash}.mp4", b"other")
    add_downloaded_video(db_path, first_hash, "Первое", query="курятник")
    add_downloaded_video(db_path, second_hash, "Второе", query="курятник")
    add_downloaded_video(db_path, other_hash, "Другое", query="заправка")
    add_title(db_path, first_hash, "Первое название")
    add_title(db_path, second_hash, "Второе название")
    add_title(db_path, other_hash, "Другое название")

    archive = deliver(tmp_path, "ru", 10, REQUEST_ID, "курятник", retention_hours=24)

    assert archive is not None
    data = archive.read_bytes()
    assert _zip_bytes(data, "001.mp4") == b"first"
    assert _zip_bytes(data, "002.mp4") == b"second"
    assert sorted(_zip_entries(data)) == ["001.json", "001.mp4", "002.json", "002.mp4"]
    assert not first.exists()
    assert not second.exists()
    assert other.is_file()


def test_deliver_query_is_case_sensitive(tmp_path: Path) -> None:
    sha256 = "a" * 64
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{sha256}.mp4")
    add_downloaded_video(
        tmp_path / "db" / "db.sqlite3",
        sha256,
        "Описание",
        query="Курятник",
    )
    add_title(tmp_path / "db" / "db.sqlite3", sha256, "Название с регистром")

    assert deliver(tmp_path, "ru", 1, REQUEST_ID, "курятник", retention_hours=24) is None
    assert source.is_file()


def test_deliver_returns_none_when_query_has_no_matches(tmp_path: Path) -> None:
    sha256 = "a" * 64
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{sha256}.mp4")
    add_downloaded_video(
        tmp_path / "db" / "db.sqlite3",
        sha256,
        "Описание",
        query="заправка",
    )
    add_title(tmp_path / "db" / "db.sqlite3", sha256, "Название другой темы")

    assert deliver(tmp_path, "ru", 1, REQUEST_ID, "курятник", retention_hours=24) is None
    assert source.is_file()
    assert not _archive_path(tmp_path).exists()


def test_deliver_query_searches_only_titled_files(tmp_path: Path) -> None:
    named_hash = "a" * 64
    untitled_hash = "b" * 64
    other_hash = "c" * 64
    named = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{named_hash}.mp4", b"named")
    untitled = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{untitled_hash}.mp4", b"untitled")
    other = touch_mp4(tmp_path / CONTENT_DIR / "ru" / f"{other_hash}.mp4", b"other")
    db_path = tmp_path / "db" / "db.sqlite3"
    add_downloaded_video(db_path, named_hash, "Первое", query="курятник")
    add_downloaded_video(db_path, untitled_hash, "Второе", query="курятник")
    add_downloaded_video(db_path, other_hash, "Третье", query="заправка")
    add_title(db_path, named_hash, "Названное про курятник")
    add_title(db_path, other_hash, "Названное про заправку")

    archive = deliver(tmp_path, "ru", 10, REQUEST_ID, "курятник", retention_hours=24)

    assert archive is not None
    data = archive.read_bytes()
    assert _zip_entries(data) == ["001.mp4", "001.json"]
    assert _zip_bytes(data, "001.mp4") == b"named"
    assert _zip_title(data) == "Названное про курятник"
    assert not named.exists()
    assert untitled.is_file()
    assert other.is_file()


def test_deliver_with_query_and_missing_database_returns_none(tmp_path: Path) -> None:
    source = touch_mp4(tmp_path / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"))

    assert deliver(tmp_path, "ru", 1, REQUEST_ID, "курятник", retention_hours=24) is None
    assert source.is_file()


def test_list_archives_returns_live_entries_newest_first(tmp_path: Path) -> None:
    older = _touch_archive(tmp_path, data=b"older")
    newer = _touch_archive(
        tmp_path,
        language="en",
        data=b"newer",
        created_at=_MOMENT + timedelta(hours=1),
    )

    archives = list_archives(tmp_path, 24, now=_MOMENT + timedelta(hours=2))

    assert [archive.language for archive in archives] == ["en", "ru"]
    assert archives[0].request_id == REQUEST_ID
    assert archives[0].size == len(b"newer")
    assert archives[0].created_at == _MOMENT + timedelta(hours=1)
    assert archives[0].expires_at == _MOMENT + timedelta(hours=25)
    assert archives[1].size == len(b"older")
    assert older.is_file()
    assert newer.is_file()


def test_list_archives_skips_expired_tmp_and_non_uuid_files(
    tmp_path: Path,
    log_records: list[dict[str, Any]],
) -> None:
    fresh = _touch_archive(tmp_path, data=b"fresh")
    expired = _touch_archive(
        tmp_path,
        request_id=UUID(int=2),
        data=b"expired",
        created_at=_MOMENT - timedelta(hours=25),
    )
    directory = fresh.parent
    tmp_file = directory / f"{REQUEST_ID}.zip.tmp"
    tmp_file.write_bytes(b"tmp")
    invalid = directory / "not-a-uuid.zip"
    invalid.write_bytes(b"invalid")
    notes = directory / "notes.txt"
    notes.write_text("keep", encoding="utf-8")

    archives = list_archives(tmp_path, 24, now=_MOMENT)

    assert [archive.request_id for archive in archives] == [REQUEST_ID]
    assert fresh.is_file()
    assert expired.is_file()
    assert tmp_file.is_file()
    assert invalid.is_file()
    assert notes.is_file()
    records = [record for record in log_records if record["function"] == "list_archives"]
    assert [record["level"].name for record in records] == ["DEBUG"]
    assert records[0]["message"] == "Пропущен архив с не-UUID именем not-a-uuid.zip"
    assert records[0]["extra"] == {"path": str(invalid), "language": "ru"}


def test_list_archives_without_archive_directory_returns_empty(tmp_path: Path) -> None:
    assert list_archives(tmp_path, 24, now=_MOMENT) == ()


def test_list_archives_logs_archive_directory_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive_root = tmp_path / ARCHIVE_DIR
    archive_root.mkdir()
    original_iterdir = Path.iterdir

    def _deny_archive(self: Path) -> object:
        if self == archive_root:
            raise PermissionError("permission denied")
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _deny_archive)

    assert list_archives(tmp_path, 24, now=_MOMENT) == ()


def test_list_archives_logs_language_directory_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = tmp_path / ARCHIVE_DIR / "ru"
    directory.mkdir(parents=True)
    original_glob = Path.glob

    def _deny_language(self: Path, pattern: str) -> object:
        if self == directory:
            raise PermissionError("permission denied")
        return original_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", _deny_language)

    assert list_archives(tmp_path, 24, now=_MOMENT) == ()


def test_list_archives_skips_archive_with_unreadable_stat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = _touch_archive(tmp_path)
    original_is_file = Path.is_file
    original_stat = Path.stat

    def _present(self: Path) -> bool:
        if self == archive:
            return True
        return original_is_file(self)

    def _deny_stat(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        if self == archive:
            raise PermissionError("permission denied")
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", _present)
    monkeypatch.setattr(Path, "stat", _deny_stat)

    assert list_archives(tmp_path, 24, now=_MOMENT) == ()


def test_find_archive_returns_fresh_file(tmp_path: Path) -> None:
    archive = _touch_archive(tmp_path)

    found = find_archive(tmp_path, "ru", REQUEST_ID, 24, now=_MOMENT)

    assert found == archive


def test_find_archive_returns_none_for_missing_or_expired_file(tmp_path: Path) -> None:
    assert find_archive(tmp_path, "ru", REQUEST_ID, 24, now=_MOMENT) is None

    archive = _touch_archive(tmp_path, created_at=_MOMENT - timedelta(hours=25))

    assert find_archive(tmp_path, "ru", REQUEST_ID, 24, now=_MOMENT) is None
    assert archive.is_file()


def test_find_archive_rejects_invalid_language(tmp_path: Path) -> None:
    _touch_archive(tmp_path)

    assert find_archive(tmp_path, "../ru", REQUEST_ID, 24, now=_MOMENT) is None


def test_find_archive_returns_none_when_stat_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = _touch_archive(tmp_path)
    original_stat = Path.stat

    def _deny(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        if self == archive:
            raise PermissionError("permission denied")
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", lambda _path: True)
    monkeypatch.setattr(Path, "stat", _deny)

    assert find_archive(tmp_path, "ru", REQUEST_ID, 24, now=_MOMENT) is None


def test_count_archive_files_counts_mp4_entries(tmp_path: Path) -> None:
    touch_mp4(tmp_path / CONTENT_DIR / "ru" / "a.mp4", b"first")
    touch_mp4(tmp_path / CONTENT_DIR / "ru" / "b.mp4", b"second")
    add_title(tmp_path / "db" / "db.sqlite3", "a", "Первое название")
    add_title(tmp_path / "db" / "db.sqlite3", "b", "Второе название")
    archive = deliver(tmp_path, "ru", 10, REQUEST_ID, retention_hours=24)
    assert archive is not None

    assert count_archive_files(archive) == 2


def test_list_archives_includes_remote_sidecar_without_zip(tmp_path: Path) -> None:
    _sidecar(
        tmp_path,
        status="ready",
        size=303,
        files=2,
        url="https://filebin.net/cf-11111111-1111-4111-8111-111111111111/11111111-1111-4111-8111-111111111111.zip",
    )

    archives = list_archives(tmp_path, 24, now=_MOMENT)

    assert len(archives) == 1
    assert archives[0].storage == "remote"
    assert (
        archives[0].url
        == "https://filebin.net/cf-11111111-1111-4111-8111-111111111111/11111111-1111-4111-8111-111111111111.zip"
    )
    assert archives[0].size == 303
    assert archives[0].files == 2
    assert archives[0].created_at == _MOMENT
    assert archives[0].expires_at == _MOMENT + timedelta(hours=24)


def test_list_archives_includes_ready_local_sidecar_with_zip(tmp_path: Path) -> None:
    _touch_archive(tmp_path, data=b"local")
    _sidecar(tmp_path, status="ready_local", size=5, files=1)

    archives = list_archives(tmp_path, 24, now=_MOMENT)

    assert len(archives) == 1
    assert archives[0].storage == "local"
    assert archives[0].url is None
    assert archives[0].files == 1


@pytest.mark.parametrize("status", ["ready", "ready_local"])
def test_list_archives_copies_the_sidecar_profile(tmp_path: Path, status: str) -> None:
    _touch_archive(tmp_path, data=b"local")
    _sidecar(
        tmp_path,
        status=status,
        size=5,
        files=1,
        url=(
            "https://filebin.net/cf-11111111-1111-4111-8111-111111111111/archive.zip"
            if status == "ready"
            else None
        ),
        profile="dating/profile_1",
    )

    archives = list_archives(tmp_path, 24, now=_MOMENT)

    assert len(archives) == 1
    assert archives[0].profile == "dating/profile_1"


def test_list_archives_returns_no_profile_for_a_legacy_zip(tmp_path: Path) -> None:
    _touch_archive(tmp_path, data=b"legacy")

    archives = list_archives(tmp_path, 24, now=_MOMENT)

    assert len(archives) == 1
    assert archives[0].profile is None


def test_list_archives_skips_ready_local_without_zip(tmp_path: Path) -> None:
    _sidecar(tmp_path, status="ready_local", size=5, files=1)

    assert list_archives(tmp_path, 24, now=_MOMENT) == ()


def test_list_archives_prefers_remote_sidecar_over_local_zip(tmp_path: Path) -> None:
    _touch_archive(tmp_path, data=b"still-here")
    _sidecar(
        tmp_path,
        status="ready",
        size=10,
        files=1,
        url="https://filebin.net/cf-11111111-1111-4111-8111-111111111111/11111111-1111-4111-8111-111111111111.zip",
    )

    archives = list_archives(tmp_path, 24, now=_MOMENT)

    assert len(archives) == 1
    assert archives[0].storage == "remote"


def test_resolve_archive_returns_remote_url_without_zip(tmp_path: Path) -> None:
    _sidecar(
        tmp_path,
        status="ready",
        size=10,
        files=1,
        url="https://filebin.net/cf-11111111-1111-4111-8111-111111111111/11111111-1111-4111-8111-111111111111.zip",
    )

    location = resolve_archive(tmp_path, "ru", REQUEST_ID, 24, now=_MOMENT)

    assert location is not None
    assert location.storage == "remote"
    assert (
        location.url
        == "https://filebin.net/cf-11111111-1111-4111-8111-111111111111/11111111-1111-4111-8111-111111111111.zip"
    )
    assert location.path is None
    assert find_archive(tmp_path, "ru", REQUEST_ID, 24, now=_MOMENT) is None


def test_resolve_archive_ready_local_without_zip_is_missing(tmp_path: Path) -> None:
    _sidecar(tmp_path, status="ready_local", size=10, files=1)

    assert resolve_archive(tmp_path, "ru", REQUEST_ID, 24, now=_MOMENT) is None


def test_resolve_archive_removes_expired_sidecar(tmp_path: Path) -> None:
    _sidecar(
        tmp_path,
        status="ready",
        url="https://filebin.net/cf-11111111-1111-4111-8111-111111111111/11111111-1111-4111-8111-111111111111.zip",
        created_at=_MOMENT - timedelta(hours=25),
        expires_at=_MOMENT - timedelta(hours=1),
    )

    assert resolve_archive(tmp_path, "ru", REQUEST_ID, 24, now=_MOMENT) is None
    assert not (tmp_path / ARCHIVE_DIR / "ru" / f"{REQUEST_ID}.json").exists()


def test_cleanup_removes_expired_sidecar_and_local_zip(tmp_path: Path) -> None:
    archive = _touch_archive(
        tmp_path,
        data=b"local",
        created_at=_MOMENT - timedelta(hours=25),
    )
    _sidecar(
        tmp_path,
        status="ready_local",
        created_at=_MOMENT - timedelta(hours=25),
        expires_at=_MOMENT - timedelta(hours=1),
    )

    cleanup_expired_archives(tmp_path, 24, now=_MOMENT)

    assert not archive.exists()
    assert not (tmp_path / ARCHIVE_DIR / "ru" / f"{REQUEST_ID}.json").exists()


def test_cleanup_keeps_fresh_sidecar(tmp_path: Path) -> None:
    _sidecar(
        tmp_path,
        status="ready",
        url="https://filebin.net/cf-11111111-1111-4111-8111-111111111111/11111111-1111-4111-8111-111111111111.zip",
    )

    cleanup_expired_archives(tmp_path, 24, now=_MOMENT)

    assert (tmp_path / ARCHIVE_DIR / "ru" / f"{REQUEST_ID}.json").is_file()


def test_deliver_by_profile_returns_only_its_stock(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    add_profile(tmp_path, "dating", "profile_2")
    first = add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
        data=b"first",
    )
    other = add_profile_video(
        tmp_path,
        "dating",
        "profile_2",
        filename="dating_profile_2_run_001.mp4",
        data=b"other",
    )
    supplier = touch_mp4(tmp_path / CONTENT_DIR / "ru" / ("a" * 64 + ".mp4"), b"supplier")
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_1_run_001", "Первое")
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_2_run_001", "Второе")
    add_title(tmp_path / "db" / "db.sqlite3", "a" * 64, "Поставщик")

    archive = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        retention_hours=24,
    )

    assert archive is not None
    data = archive.read_bytes()
    assert _zip_entries(data) == ["001.mp4", "001.json"]
    assert _zip_bytes(data, "001.mp4") == b"first"
    assert _zip_title(data) == "Первое"
    assert not first.exists()
    assert other.is_file()
    assert supplier.is_file()


def test_deliver_by_profile_uses_request_language(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1", language="en")
    source = add_profile_video(tmp_path, "dating", "profile_1", language="en", data=b"english")
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_1_run_001", "English title")

    archive = deliver(
        tmp_path,
        "en",
        1,
        REQUEST_ID,
        profile="dating/profile_1",
        retention_hours=24,
    )

    assert archive == tmp_path / ARCHIVE_DIR / "en" / f"{REQUEST_ID}.zip"
    assert not source.exists()
    assert not (tmp_path / ARCHIVE_DIR / "ru").exists()


def test_deliver_by_profile_of_another_language_raises_delivery_error(
    tmp_path: Path,
) -> None:
    add_profile(tmp_path, "dating", "profile_1", language="en")
    source = add_profile_video(tmp_path, "dating", "profile_1", language="en", data=b"english")
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_1_run_001", "English title")

    with pytest.raises(DeliveryError, match="язык профиля"):
        deliver(
            tmp_path,
            "ru",
            1,
            REQUEST_ID,
            profile="dating/profile_1",
            retention_hours=24,
        )

    assert source.is_file()
    assert not (tmp_path / ARCHIVE_DIR).exists()


def test_deliver_by_profile_without_matching_stock_returns_none(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    other = add_profile_video(
        tmp_path,
        "dating",
        "profile_2",
        filename="dating_profile_2_run_001.mp4",
    )
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_2_run_001", "Чужое")

    assert (
        deliver(
            tmp_path,
            "ru",
            1,
            REQUEST_ID,
            profile="dating/profile_1",
            retention_hours=24,
        )
        is None
    )
    assert other.is_file()
    assert not _archive_path(tmp_path).exists()


def test_deliver_by_profile_missing_raises_profile_error(tmp_path: Path) -> None:
    with pytest.raises(ProfileError, match="профиль не найден"):
        deliver(
            tmp_path,
            "ru",
            1,
            REQUEST_ID,
            profile="dating/missing",
            retention_hours=24,
        )


def test_general_delivery_keeps_photos_out_of_the_archive(tmp_path: Path) -> None:
    video_hash = "a" * 64
    video = touch_mp4(
        tmp_path / CONTENT_DIR / "general" / "ru" / f"{video_hash}.mp4",
        b"video",
    )
    photo = touch_photo(
        tmp_path / CONTENT_DIR / "general" / "ru" / "post.jpg",
        b"photo",
        text="Текст поста",
    )
    add_title(tmp_path / "db" / "db.sqlite3", video_hash, "Общее видео")

    archive = deliver(tmp_path, "ru", 10, REQUEST_ID, retention_hours=24)

    assert archive is not None
    data = archive.read_bytes()
    assert _zip_entries(data) == ["001.mp4", "001.json"]
    assert _zip_sidecar(data) == {
        "asset_id": _asset_id(tmp_path, video.relative_to(tmp_path).as_posix()),
        "title": "Общее видео",
        "hashtags": [],
    }
    assert not video.exists()
    assert photo.is_file()
    assert photo.with_suffix(".json").is_file()


def test_photo_delivery_without_a_profile_returns_none(tmp_path: Path) -> None:
    photo = touch_photo(
        tmp_path / CONTENT_DIR / "general" / "ru" / "post.jpg",
        text="Текст поста",
    )

    assert (
        deliver(
            tmp_path,
            "ru",
            1,
            REQUEST_ID,
            content_type=ContentType.PHOTO,
            retention_hours=24,
        )
        is None
    )
    assert photo.is_file()
    assert not _archive_path(tmp_path).exists()


def test_profile_delivery_of_photos_builds_a_photo_archive(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    video = add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
        data=b"video",
    )
    photo = touch_photo(
        tmp_path / CONTENT_DIR / "dating" / "ru" / "dating_profile_1_post_001.jpg",
        b"photo",
        text="Текст поста",
    )
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_1_run_001", "Профильное видео")

    archive = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        content_type=ContentType.PHOTO,
        retention_hours=24,
    )

    assert archive is not None
    data = archive.read_bytes()
    assert _zip_entries(data) == ["001.jpg", "001.json"]
    assert _zip_bytes(data, "001.jpg") == b"photo"
    assert _zip_sidecar(data) == {
        "asset_id": _asset_id(tmp_path, photo.relative_to(tmp_path).as_posix()),
        "text": "Текст поста",
    }
    assert not photo.exists()
    assert not photo.with_suffix(".json").exists()
    assert video.is_file()


def test_profile_delivery_of_videos_keeps_photos(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    video = add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
        data=b"video",
    )
    photo = touch_photo(
        tmp_path / CONTENT_DIR / "dating" / "ru" / "dating_profile_1_post_001.jpg",
        text="Текст поста",
    )
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_1_run_001", "Профильное видео")

    archive = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        retention_hours=24,
    )

    assert archive is not None
    data = archive.read_bytes()
    assert _zip_entries(data) == ["001.mp4", "001.json"]
    assert _zip_sidecar(data) == {
        "asset_id": _asset_id(tmp_path, video.relative_to(tmp_path).as_posix()),
        "title": "Профильное видео",
        "hashtags": [],
    }
    assert not video.exists()
    assert photo.is_file()
    assert photo.with_suffix(".json").is_file()


def test_fixed_profile_delivers_untitled_video_with_profile_title_and_hashtags(
    tmp_path: Path,
) -> None:
    add_profile(
        tmp_path,
        "dating",
        "profile_1",
        delivery={
            "title": {"mode": "fixed", "value": "Давай знакомиться ✨"},
            "hashtags": ["#знакомиться", "#dating"],
        },
    )
    source = add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
        data=b"video",
    )

    archive = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        retention_hours=24,
    )

    assert archive is not None
    data = archive.read_bytes()
    assert _zip_entries(data) == ["001.mp4", "001.json"]
    assert _zip_sidecar(data) == {
        "asset_id": _asset_id(tmp_path, source.relative_to(tmp_path).as_posix()),
        "title": "Давай знакомиться ✨",
        "hashtags": ["#знакомиться", "#dating"],
    }
    assert not source.exists()


def test_fixed_profile_ignores_stored_title(tmp_path: Path) -> None:
    add_profile(
        tmp_path,
        "dating",
        "profile_1",
        delivery={"title": {"mode": "fixed", "value": "Название профиля"}},
    )
    add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
    )
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_1_run_001", "Старое название")

    archive = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        retention_hours=24,
    )

    assert archive is not None
    assert _zip_sidecar(archive.read_bytes())["title"] == "Название профиля"


def test_generated_profile_without_title_is_not_delivered(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    source = add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
    )

    assert (
        deliver(
            tmp_path,
            "ru",
            1,
            REQUEST_ID,
            profile="dating/profile_1",
            retention_hours=24,
        )
        is None
    )
    assert source.is_file()
    assert not _archive_path(tmp_path).exists()


def test_generated_profile_writes_title_and_hashtags(tmp_path: Path) -> None:
    add_profile(
        tmp_path,
        "dating",
        "profile_1",
        delivery={
            "title": {
                "mode": "generated",
                "model": "profile-model",
                "rules": "- Describe the visible action.",
            },
            "hashtags": ["#dating"],
        },
    )
    source = add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
    )
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_1_run_001", "Название видео")

    archive = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        retention_hours=24,
    )

    assert archive is not None
    assert _zip_sidecar(archive.read_bytes()) == {
        "asset_id": _asset_id(tmp_path, source.relative_to(tmp_path).as_posix()),
        "title": "Название видео",
        "hashtags": ["#dating"],
    }


def test_none_profile_delivers_an_untitled_video_with_a_null_title(tmp_path: Path) -> None:
    add_profile(
        tmp_path,
        "dating",
        "profile_1",
        delivery={"title": {"mode": "none"}},
    )
    source = add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
        data=b"video",
    )

    archive = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        retention_hours=24,
    )

    assert archive is not None
    assert _zip_sidecar(archive.read_bytes()) == {
        "asset_id": _asset_id(tmp_path, source.relative_to(tmp_path).as_posix()),
        "title": None,
        "hashtags": [],
    }
    assert not source.exists()


def test_photo_profile_with_delivery_keeps_text_only_sidecar(tmp_path: Path) -> None:
    add_profile(
        tmp_path,
        "dating",
        "profile_1",
        delivery={
            "title": {"mode": "fixed", "value": "Название профиля"},
            "hashtags": ["#dating"],
        },
    )
    photo = touch_photo(
        tmp_path / CONTENT_DIR / "dating" / "ru" / "dating_profile_1_post_001.jpg",
        b"photo",
        text="Текст поста",
    )

    archive = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        content_type=ContentType.PHOTO,
        retention_hours=24,
    )

    assert archive is not None
    assert _zip_sidecar(archive.read_bytes()) == {
        "asset_id": _asset_id(tmp_path, photo.relative_to(tmp_path).as_posix()),
        "text": "Текст поста",
    }
    assert not photo.exists()


@pytest.mark.parametrize("sidecar", [None, "{}"])
def test_photo_without_text_is_delivered_with_empty_text(
    tmp_path: Path,
    sidecar: str | None,
) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    photo = touch_photo(
        tmp_path / CONTENT_DIR / "dating" / "ru" / "dating_profile_1_post_001.png",
        b"photo",
    )
    if sidecar is not None:
        photo.with_suffix(".json").write_text(sidecar, encoding="utf-8")

    archive = deliver(
        tmp_path,
        "ru",
        1,
        REQUEST_ID,
        profile="dating/profile_1",
        content_type=ContentType.PHOTO,
        retention_hours=24,
    )

    assert archive is not None
    data = archive.read_bytes()
    assert _zip_entries(data) == ["001.png", "001.json"]
    assert _zip_sidecar(data)["text"] == ""
    assert not photo.exists()


def test_photo_with_broken_sidecar_is_delivered_without_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    photo = touch_photo(
        tmp_path / CONTENT_DIR / "dating" / "ru" / "dating_profile_1_post_001.jpg",
        b"photo",
        text="Текст поста",
    )
    sidecar = photo.with_suffix(".json")
    original_sync = delivery_service.sync_stock

    def _sync_then_break(sync_dir: Path) -> int:
        count = original_sync(sync_dir)
        sidecar.write_text("{broken after sync", encoding="utf-8")
        return count

    monkeypatch.setattr(delivery_service, "sync_stock", _sync_then_break)

    archive = deliver(
        tmp_path,
        "ru",
        1,
        REQUEST_ID,
        profile="dating/profile_1",
        content_type=ContentType.PHOTO,
        retention_hours=24,
    )

    assert archive is not None
    assert _zip_sidecar(archive.read_bytes())["text"] == ""
    records = [record for record in log_records if record["function"] == "_photo_text"]
    assert [record["level"].name for record in records] == ["WARNING"]
    assert records[0]["extra"]["path"] == str(sidecar)
    assert "{broken after sync" not in records[0]["message"]


class _CardWriter:
    """Text model port that returns one fixed card answer."""

    def write(self, system_prompt: str) -> str:
        del system_prompt
        return "<result><block>Первая строка\nВторая строка</block><block>Пиши мне</block></result>"


def test_producer_photo_post_is_scanned_and_delivered_with_its_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(
        tmp_path / "profiles",
        width=544,
        height=960,
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo", "qa": ["image"]}],
    )
    settings = GeneratorSettings(output_dir=tmp_path / "generated", safety_enabled=False)
    run_id = "20260101T000000Z"
    artifacts = CardProducer().produce_layer(
        Layer("card", "card", (), ArtifactKind.PHOTO, ("image",)),
        (),
        PipelineContext(
            profiles=(SimpleNamespace(name="dating/profile_2"),),
            count=1,
            data_dir=tmp_path,
            settings=settings,
            run_id=run_id,
            now=datetime(2026, 1, 1, tzinfo=UTC),
        ),
    )
    profile = load_profile("dating/profile_2", tmp_path / "profiles")
    run_dir = tmp_path / "generated" / "ru" / "dating_profile_2" / run_id
    item = SimpleNamespace(
        run_id=run_id,
        profile="dating/profile_2",
        file=artifacts[0].item,
        producer="card",
        type="photo",
        source_path=str(artifacts[0].path),
    )
    seed_text_profile(tmp_path, "dating/profile_2")
    postprocess.write_text(profile, item, run_dir, _CardWriter(), None, random.Random(1))
    monkeypatch.setattr(
        postprocess.overlay,
        "_load_font",
        lambda path, size: ImageFont.load_default(size=size),
    )
    postprocess.assemble_photo(profile, item, run_dir, tmp_path)

    scanned = stock_files(
        tmp_path / CONTENT_DIR,
        tmp_path / "profiles",
        content_type=ContentType.PHOTO,
    )
    assert len(scanned) == 1
    assert scanned[0].content_type is ContentType.PHOTO
    assert scanned[0].profile_id == "dating/profile_2"

    archive = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_2",
        content_type=ContentType.PHOTO,
        retention_hours=24,
    )

    assert archive is not None
    data = archive.read_bytes()
    assert _zip_entries(data) == ["001.jpg", "001.json"]
    assert _zip_sidecar(data) == {
        "asset_id": _asset_id(tmp_path, scanned[0].path.relative_to(tmp_path).as_posix()),
        "text": "Первая строка\nВторая строка\nПиши мне",
    }
    with Image.open(io.BytesIO(_zip_bytes(data, "001.jpg"))) as image:
        assert image.size == (544, 960)
    assert scanned[0].path.exists() is False
    assert not scanned[0].path.with_suffix(".json").exists()


def test_profile_delivery_keeps_uniqueization_out_of_the_sidecar(
    tmp_path: Path,
) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    video = add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001_uniq.mp4",
        data=b"uniq-video",
    )
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_1_run_001_uniq", "Название")
    item = _add_uniqueization(tmp_path, video)

    archive = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        retention_hours=24,
    )

    assert archive is not None
    data = archive.read_bytes()
    assert _zip_entries(data) == ["001.mp4", "001.json"]
    assert _zip_sidecar(data) == {
        "asset_id": _asset_id(tmp_path, video.relative_to(tmp_path).as_posix()),
        "title": "Название",
        "hashtags": [],
    }
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        row = connection.execute(
            "SELECT uniqueization FROM delivery_manifest WHERE request_id = ?",
            (str(REQUEST_ID),),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    snapshot = json.loads(str(row["uniqueization"]))
    assert snapshot["copy_id"] == item.copy_id
    assert snapshot["seed"] == 17
    assert snapshot["effects"] == [{"name": "grain", "opacity": 0.1}]


def test_legacy_profile_video_has_no_uniqueization_key(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    source = add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
        data=b"legacy",
    )
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_1_run_001", "Название")

    archive = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        retention_hours=24,
    )

    assert archive is not None
    assert _zip_sidecar(archive.read_bytes()) == {
        "asset_id": _asset_id(tmp_path, source.relative_to(tmp_path).as_posix()),
        "title": "Название",
        "hashtags": [],
    }


def test_general_delivery_never_writes_uniqueization(tmp_path: Path) -> None:
    general = touch_mp4(tmp_path / CONTENT_DIR / "general" / "ru" / ("a" * 64 + ".mp4"), b"general")
    add_title(tmp_path / "db" / "db.sqlite3", "a" * 64, "Общее название")
    _add_uniqueization(tmp_path, general)

    archive = deliver(tmp_path, "ru", 10, REQUEST_ID, retention_hours=24)

    assert archive is not None
    assert _zip_sidecar(archive.read_bytes()) == {
        "asset_id": _asset_id(tmp_path, general.relative_to(tmp_path).as_posix()),
        "title": "Общее название",
        "hashtags": [],
    }
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        row = connection.execute(
            "SELECT profile_id, uniqueization FROM delivery_manifest WHERE request_id = ?",
            (str(REQUEST_ID),),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    assert row["profile_id"] is None
    assert row["uniqueization"] is None


def test_photo_with_uniqueization_row_keeps_text_only_sidecar(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    photo = touch_photo(
        tmp_path / CONTENT_DIR / "dating" / "ru" / "dating_profile_1_post_001.jpg",
        b"photo",
        text="Текст поста",
    )
    _add_uniqueization(tmp_path, photo)

    archive = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        content_type=ContentType.PHOTO,
        retention_hours=24,
    )

    assert archive is not None
    sidecar = _zip_sidecar(archive.read_bytes())
    assert sidecar == {
        "asset_id": _asset_id(tmp_path, photo.relative_to(tmp_path).as_posix()),
        "text": "Текст поста",
    }
