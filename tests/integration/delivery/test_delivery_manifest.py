"""Delivery snapshot: values actually handed out and their retention."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from tests.unit.common.delivery_helpers import REQUEST_ID, add_title, touch_mp4, touch_photo
from tests.unit.common.profile_helpers import add_profile, add_profile_video

from content_factory.constants import CONTENT_DIR, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.stock import upsert_uniqueization
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.stock.uniqueization import StockUniqueization
from content_factory.services.delivery.service import deliver


def _delivery_rows(data_dir: Path) -> list[dict[str, Any]]:
    """Read every delivery snapshot row of a test database."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        rows = connection.execute(
            """
            SELECT request_id, content_id, entry, path, asset_sha256, language,
                   content_type, profile_id, title, hashtags, text, uniqueization,
                   delivered_at, expires_at
            FROM delivery_manifest
            ORDER BY entry
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def _sidecar(archive: Path) -> dict[str, object]:
    """Read the first sidecar of a delivery archive."""
    with zipfile.ZipFile(io.BytesIO(archive.read_bytes())) as bundle:
        return dict(json.loads(bundle.read("001.json")))


def test_video_snapshot_keeps_the_delivered_title_and_hashtags(tmp_path: Path) -> None:
    add_profile(
        tmp_path,
        "dating",
        "profile_1",
        delivery={
            "title": {"mode": "fixed", "value": "Фактическое название"},
            "hashtags": ["#dating", "#вечер"],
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
    sidecar = _sidecar(archive)
    row = _delivery_rows(tmp_path)[0]
    assert row["request_id"] == str(REQUEST_ID)
    assert row["content_id"] == sidecar["content_id"]
    assert row["entry"] == 1
    assert row["path"] == source.relative_to(tmp_path).as_posix()
    assert row["asset_sha256"] == hashlib.sha256(b"video").hexdigest()
    assert row["language"] == "ru"
    assert row["content_type"] == "video"
    assert row["profile_id"] == "dating/profile_1"
    assert row["title"] == "Фактическое название"
    assert json.loads(str(row["hashtags"])) == ["#dating", "#вечер"]
    assert row["text"] is None
    assert row["uniqueization"] is None


def test_photo_snapshot_keeps_the_delivered_text_without_a_title(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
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
    row = _delivery_rows(tmp_path)[0]
    assert row["content_id"] == _sidecar(archive)["content_id"]
    assert row["path"] == photo.relative_to(tmp_path).as_posix()
    assert row["content_type"] == "photo"
    assert row["title"] is None
    assert json.loads(str(row["hashtags"])) == []
    assert row["text"] == "Текст поста"


def test_uniq_snapshot_keeps_the_provenance_out_of_the_sidecar(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    video = add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001_uniq.mp4",
        data=b"uniq-video",
    )
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_1_run_001_uniq", "Название")
    item = StockUniqueization(
        path=video.relative_to(tmp_path).as_posix(),
        copy_id="a" * 64,
        source_sha256="b" * 64,
        copy_index=1,
        copy_sha256="c" * 64,
        engine_version="0.2.0",
        recipe_version="recipe-1",
        seed=17,
        effects=[{"name": "grain", "opacity": 0.1}],
        qc={"passed": True, "checks": {"frames": 12}},
        created_at="2026-05-01T00:00:00+00:00",
    )
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        upsert_uniqueization(connection, item)
        connection.commit()
    finally:
        connection.close()

    archive = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        retention_hours=24,
    )

    assert archive is not None
    assert "uniqueization" not in _sidecar(archive)
    snapshot = json.loads(str(_delivery_rows(tmp_path)[0]["uniqueization"]))
    assert snapshot["copy_id"] == item.copy_id
    assert snapshot["seed"] == 17
    assert snapshot["effects"] == [{"name": "grain", "opacity": 0.1}]


def test_repeated_request_keeps_one_snapshot_and_content_id(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
        data=b"video",
    )
    add_title(tmp_path / "db" / "db.sqlite3", "dating_profile_1_run_001", "Название")

    first = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        retention_hours=24,
    )
    second = deliver(
        tmp_path,
        "ru",
        10,
        REQUEST_ID,
        profile="dating/profile_1",
        retention_hours=24,
    )

    assert first is not None and second is not None
    rows = _delivery_rows(tmp_path)
    assert len(rows) == 1
    assert _sidecar(first)["content_id"] == _sidecar(second)["content_id"]
    assert rows[0]["content_id"] == _sidecar(first)["content_id"]


def test_snapshot_and_content_manifest_share_a_180_day_deadline(tmp_path: Path) -> None:
    moment = datetime.now(UTC)
    source = touch_mp4(tmp_path / CONTENT_DIR / "general" / "ru" / ("a" * 64 + ".mp4"), b"video")
    add_title(tmp_path / "db" / "db.sqlite3", "a" * 64, "Название")

    archive = deliver(tmp_path, "ru", 1, REQUEST_ID, retention_hours=24, now=moment)

    assert archive is not None
    row = _delivery_rows(tmp_path)[0]
    delivered = datetime.fromisoformat(str(row["delivered_at"]))
    expires = datetime.fromisoformat(str(row["expires_at"]))
    assert delivered == moment
    assert expires - delivered == timedelta(days=180)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        manifest = connection.execute(
            "SELECT expires_at FROM content_manifest WHERE path = ?",
            (source.relative_to(tmp_path).as_posix(),),
        ).fetchone()
    finally:
        connection.close()
    assert manifest is not None
    assert manifest["expires_at"] == row["expires_at"]


def test_snapshot_survives_stock_and_content_manifest_deletion(tmp_path: Path) -> None:
    add_profile(tmp_path, "dating", "profile_1")
    add_profile_video(
        tmp_path,
        "dating",
        "profile_1",
        filename="dating_profile_1_run_001.mp4",
        data=b"video",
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
    snapshot = _delivery_rows(tmp_path)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        connection.execute("DELETE FROM stock_items")
        connection.execute("DELETE FROM content_manifest")
        connection.commit()
    finally:
        connection.close()

    assert _delivery_rows(tmp_path) == snapshot
