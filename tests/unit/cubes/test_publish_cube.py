"""Local publish cube: stock pair publication, invariants and rollback."""

from __future__ import annotations

import hashlib
import json
import shutil
import threading
from pathlib import Path
from typing import Any

import pytest
from tests.unit.common.profile_helpers import make_programmatic_profile

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcomeStatus,
)
from content_factory.services.cubes import PublishCube
from content_factory.services.cubes import publish as publish_module


def _context(tmp_path: Path) -> CubeContext:
    work = tmp_path / "work"
    data = tmp_path / "data"
    work.mkdir()
    data.mkdir()
    return CubeContext(data_dir=data, work_dir=work)


def _pair(
    context: CubeContext,
    *,
    media_name: str = "clip.mp4",
    media: bytes = b"video bytes",
    sidecar: object | None = None,
    sidecar_name: str | None = None,
    raw_sidecar: str | None = None,
) -> tuple[Path, Path]:
    media_path = context.work_dir / media_name
    media_path.parent.mkdir(parents=True, exist_ok=True)
    media_path.write_bytes(media)
    sidecar_path = (
        context.work_dir / sidecar_name
        if sidecar_name is not None
        else media_path.with_suffix(".json")
    )
    sidecar_path.parent.mkdir(parents=True, exist_ok=True)
    if raw_sidecar is not None:
        sidecar_path.write_text(raw_sidecar, encoding="utf-8")
    else:
        payload = (
            {"type": "video", "language": "ru", "title": "Красивый вечерний закат над морем"}
            if sidecar is None
            else sidecar
        )
        sidecar_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return media_path, sidecar_path


def _run(
    context: CubeContext,
    media: Path,
    sidecar: Path,
    config: dict[str, Any],
    **inputs: Any,
) -> Any:
    item = CubeItem(key="a", inputs={"media": media, "sidecar": sidecar, **inputs})
    return PublishCube().run([item], config, context=context).outcomes[0]


def _uniq_payload(media: bytes = b"video bytes", **overrides: Any) -> dict[str, Any]:
    provenance: dict[str, Any] = {
        "copy_id": "c" * 64,
        "copy_index": 1,
        "source_sha256": "d" * 64,
        "copy_sha256": hashlib.sha256(media).hexdigest(),
        "engine_profile": "dating/profile_1",
        "engine_version": "1.4.2",
        "recipe_version": "recipe-7",
        "seed": 123456,
        "effects": {"grain": 0.2, "mirror": False},
        "qc": {"engine": {"passed": True}, "hashes": True},
        "content_id": {
            "available": True,
            "checked": True,
            "similarity": 0.12,
            "reason": None,
            "max_similarity": 0.8,
        },
        "qc_passed": True,
        "status": "completed",
    }
    provenance.update(overrides)
    return provenance


def _uniqueization_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "type": "video",
        "niche": "general",
        "language": "ru",
        "origin": "uniqueization",
    }
    config.update(overrides)
    return config


def test_general_video_publishes_pair_with_mode_and_sidecar(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(
        context,
        sidecar={
            "type": "video",
            "language": "ru",
            "profile_id": "dating/profile_1",
            "title": "Красивый вечерний закат над морем",
            "text": "Текст",
            "meta": {"judge": {"score": 90}, "extra": [1, 2]},
        },
    )
    config = {"type": "video", "niche": "general", "language": "ru"}

    outcome = _run(context, media, sidecar, config)

    destination_media = context.data_dir / "content" / "general" / "ru" / "clip.mp4"
    destination_sidecar = destination_media.with_suffix(".json")
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs == {
        "media": str(destination_media.resolve()),
        "sidecar": str(destination_sidecar.resolve()),
    }
    assert destination_media.read_bytes() == media.read_bytes()
    assert destination_sidecar.read_bytes() == sidecar.read_bytes()
    assert destination_media.stat().st_mode & 0o777 == 0o644
    assert destination_sidecar.stat().st_mode & 0o777 == 0o644
    assert media.is_file() and sidecar.is_file()


@pytest.mark.parametrize("profile_id", ["dating/profile_1", "profile_1"])
def test_profile_photo_and_video_publication(tmp_path: Path, profile_id: str) -> None:
    context = _context(tmp_path)
    make_programmatic_profile(
        context.data_dir,
        "dating",
        "profile_1",
        profile_type="posts",
    )
    make_programmatic_profile(context.data_dir, "dating", "profile_2")
    photo, photo_sidecar = _pair(
        context,
        media_name="post.jpg",
        media=b"photo",
        sidecar={"type": "photo", "language": "ru", "text": "Текст поста"},
    )
    config = {
        "type": "photo",
        "niche": "dating",
        "language": "ru",
        "profile_id": profile_id,
    }

    outcome = _run(context, photo, photo_sidecar, config)

    destination = context.data_dir / "content" / "dating" / "ru" / "post.jpg"
    assert outcome.status is CubeOutcomeStatus.OK
    assert destination.read_bytes() == b"photo"
    assert destination.with_suffix(".json").read_bytes() == photo_sidecar.read_bytes()

    video_profile_id = profile_id.replace("profile_1", "profile_2")
    video, video_sidecar = _pair(context, media_name="dated.mp4", media=b"video")
    video_config = {**config, "type": "video", "profile_id": video_profile_id}
    video_outcome = _run(context, video, video_sidecar, video_config)
    assert video_outcome.status is CubeOutcomeStatus.OK
    assert (context.data_dir / "content" / "dating" / "ru" / "dated.mp4").is_file()


@pytest.mark.parametrize(
    ("profile_type", "config_type", "sidecar"),
    [
        (
            "posts",
            "video",
            {"type": "video", "language": "ru", "title": "Красивый вечерний закат над морем"},
        ),
        ("shorts", "photo", {"type": "photo", "language": "ru", "text": "Фото"}),
    ],
)
def test_profile_type_mismatch_is_failed_without_writes(
    tmp_path: Path,
    profile_type: str,
    config_type: str,
    sidecar: dict[str, Any],
) -> None:
    context = _context(tmp_path)
    make_programmatic_profile(
        context.data_dir,
        "dating",
        "profile_1",
        profile_type=profile_type,
    )
    media, sidecar_path = _pair(
        context,
        media_name="item.jpg" if config_type == "photo" else "item.mp4",
        media=b"bytes",
        sidecar=sidecar,
    )
    config = {
        "type": config_type,
        "niche": "dating",
        "language": "ru",
        "profile_id": "dating/profile_1",
    }

    outcome = _run(context, media, sidecar_path, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "тип" in str(outcome.reason)
    assert not (context.data_dir / "content").exists()


def test_photo_sidecar_without_text_is_accepted(tmp_path: Path) -> None:
    import hashlib
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    make_programmatic_profile(
        context.data_dir,
        "dating",
        "profile_1",
        profile_type="posts",
        width=640,
        height=480,
    )
    photo, sidecar = _pair(
        context,
        media_name="notext.jpg",
        media=b"photo",
        sidecar={"type": "photo", "language": "ru", "extra": [1]},
    )
    config = {
        "type": "photo",
        "niche": "dating",
        "language": "ru",
        "profile_id": "dating/profile_1",
    }

    outcome = _run(context, photo, sidecar, config)
    assert outcome.status is CubeOutcomeStatus.OK

    empty, empty_sidecar = _pair(
        context,
        media_name="empty.jpg",
        media=b"photo2",
        sidecar={"type": "photo", "language": "ru", "text": ""},
    )
    empty_outcome = _run(context, empty, empty_sidecar, config)
    assert empty_outcome.status is CubeOutcomeStatus.OK

    destination = context.data_dir / "content" / "dating" / "ru" / "notext.jpg"
    connection = sqlite3.connect(context.data_dir / DB_DIR / DB_FILENAME)
    connection.row_factory = sqlite3.Row
    try:
        manifest = connection.execute(
            "SELECT * FROM content_manifest WHERE path = ?", ("content/dating/ru/notext.jpg",)
        ).fetchone()
        stock = connection.execute(
            "SELECT * FROM stock_items WHERE path = ?", ("content/dating/ru/notext.jpg",)
        ).fetchone()
    finally:
        connection.close()
    data = json.loads(manifest["data"])
    assert manifest["profile_id"] == "dating/profile_1"
    assert manifest["profile_type"] == "posts"
    assert manifest["method"] == "programmatic"
    assert manifest["theme"] == "dating"
    assert stock["profile_id"] == "dating/profile_1"
    assert data["file"] == "notext.jpg"
    assert (
        data["sidecar_sha256"]
        == hashlib.sha256(destination.with_suffix(".json").read_bytes()).hexdigest()
    )
    assert data["width"] == 640
    assert data["height"] == 480
    assert data["extra"] == [1]


def test_generated_video_without_title_is_rejected(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(
        context,
        sidecar={"type": "video", "language": "ru", "text": "Без заголовка"},
    )
    config = {"type": "video", "niche": "general", "language": "ru"}

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "title" in str(outcome.reason)
    assert not (context.data_dir / "content").exists()


def test_publish_writes_manifest_stock_and_title(tmp_path: Path) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    media, sidecar = _pair(context)
    config = {"type": "video", "niche": "general", "language": "ru"}

    first = _run(context, media, sidecar, config)
    assert first.status is CubeOutcomeStatus.OK
    db_path = context.data_dir / DB_DIR / DB_FILENAME
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        manifest = connection.execute("SELECT * FROM content_manifest").fetchall()
        stock = connection.execute("SELECT * FROM stock_items").fetchall()
        titles = connection.execute("SELECT * FROM titles").fetchall()
    finally:
        connection.close()
    assert len(manifest) == 1
    assert manifest[0]["origin"] == "generation"
    assert manifest[0]["language"] == "ru"
    assert manifest[0]["content_type"] == "video"
    assert manifest[0]["profile_type"] is None
    assert manifest[0]["method"] is None
    assert manifest[0]["asset_id"]
    assert len(stock) == 1
    assert stock[0]["path"] == "content/general/ru/clip.mp4"
    assert stock[0]["asset_id"] == manifest[0]["asset_id"]
    assert stock[0]["delivered_at"] is None
    assert len(titles) == 1
    assert titles[0]["sha256"] == "clip"
    assert titles[0]["title"] == "Красивый вечерний закат над морем"
    data = json.loads(manifest[0]["data"])
    assert data["file"] == "clip.mp4"
    assert data["title"] == "Красивый вечерний закат над морем"

    second = _run(context, media, sidecar, config)
    assert second.status is CubeOutcomeStatus.OK
    connection = sqlite3.connect(db_path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM content_manifest").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM stock_items").fetchone()[0] == 1
        assert (
            connection.execute("SELECT asset_id FROM content_manifest").fetchone()[0]
            == manifest[0]["asset_id"]
        )
    finally:
        connection.close()


def test_publish_recovers_after_copy_without_manifest(tmp_path: Path) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    media, sidecar = _pair(context)
    destination_dir = context.data_dir / "content" / "general" / "ru"
    destination_dir.mkdir(parents=True)
    (destination_dir / "clip.mp4").write_bytes(media.read_bytes())
    (destination_dir / "clip.json").write_bytes(sidecar.read_bytes())
    config = {"type": "video", "niche": "general", "language": "ru"}

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.OK
    assert (destination_dir / "clip.mp4").read_bytes() == b"video bytes"
    connection = sqlite3.connect(context.data_dir / DB_DIR / DB_FILENAME)
    try:
        assert connection.execute("SELECT COUNT(*) FROM content_manifest").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM stock_items").fetchone()[0] == 1
    finally:
        connection.close()


def test_publish_conflict_does_not_write_manifest(tmp_path: Path) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    media, sidecar = _pair(context)
    destination_dir = context.data_dir / "content" / "general" / "ru"
    destination_dir.mkdir(parents=True)
    (destination_dir / "clip.mp4").write_bytes(b"other")
    config = {"type": "video", "niche": "general", "language": "ru"}

    outcome = _run(context, media, sidecar, config)
    assert outcome.status is CubeOutcomeStatus.FAILED
    db_path = context.data_dir / DB_DIR / DB_FILENAME
    if db_path.exists():
        connection = sqlite3.connect(db_path)
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "content_manifest" in tables:
                assert (
                    connection.execute("SELECT COUNT(*) FROM content_manifest").fetchone()[0] == 0
                )
            if "stock_items" in tables:
                assert connection.execute("SELECT COUNT(*) FROM stock_items").fetchone()[0] == 0
        finally:
            connection.close()


def test_title_without_letters_is_rejected(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(
        context,
        sidecar={"type": "video", "language": "ru", "title": "!!!"},
    )
    config = {"type": "video", "niche": "general", "language": "ru"}

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert not (context.data_dir / "content").exists()


def test_publish_reuses_stock_asset_id_when_manifest_missing(tmp_path: Path) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    media, sidecar = _pair(context)
    config = {"type": "video", "niche": "general", "language": "ru"}
    assert _run(context, media, sidecar, config).status is CubeOutcomeStatus.OK
    db_path = context.data_dir / DB_DIR / DB_FILENAME
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        original = connection.execute("SELECT asset_id FROM stock_items").fetchone()["asset_id"]
        connection.execute("DELETE FROM content_manifest")
        connection.commit()
    finally:
        connection.close()

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.OK
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        manifest = connection.execute("SELECT asset_id FROM content_manifest").fetchone()
        stock = connection.execute("SELECT asset_id FROM stock_items").fetchone()
    finally:
        connection.close()
    assert manifest["asset_id"] == original
    assert stock["asset_id"] == original


def test_publish_replaces_legacy_manifest_preserving_asset_id(tmp_path: Path) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    media, sidecar = _pair(context)
    config = {"type": "video", "niche": "general", "language": "ru"}
    assert _run(context, media, sidecar, config).status is CubeOutcomeStatus.OK
    db_path = context.data_dir / DB_DIR / DB_FILENAME
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        original = connection.execute("SELECT asset_id FROM content_manifest").fetchone()[
            "asset_id"
        ]
        connection.execute(
            "UPDATE content_manifest SET origin = 'legacy', data = ?",
            ('{"legacy": true}',),
        )
        connection.commit()
    finally:
        connection.close()

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.OK
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        manifest = connection.execute("SELECT * FROM content_manifest").fetchall()
        stock = connection.execute("SELECT * FROM stock_items").fetchall()
    finally:
        connection.close()
    assert len(manifest) == 1
    assert manifest[0]["asset_id"] == original
    assert manifest[0]["origin"] == "generation"
    assert "legacy" not in json.loads(manifest[0]["data"])
    assert stock[0]["asset_id"] == original


def test_title_conflict_with_other_file_fails_and_removes_files(tmp_path: Path) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    first_media, first_sidecar = _pair(
        context,
        media_name="first.mp4",
        sidecar={
            "type": "video",
            "language": "ru",
            "title": "Тихий вечерний закат над морем",
        },
    )
    config = {"type": "video", "niche": "general", "language": "ru"}
    assert _run(context, first_media, first_sidecar, config).status is CubeOutcomeStatus.OK

    second_media, second_sidecar = _pair(
        context,
        media_name="second.mp4",
        sidecar={
            "type": "video",
            "language": "ru",
            "title": "Тихий вечерний закат над морем",
        },
    )
    outcome = _run(context, second_media, second_sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    destination_dir = context.data_dir / "content" / "general" / "ru"
    assert not (destination_dir / "second.mp4").exists()
    assert not (destination_dir / "second.json").exists()
    connection = sqlite3.connect(context.data_dir / DB_DIR / DB_FILENAME)
    try:
        assert connection.execute("SELECT COUNT(*) FROM content_manifest").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM stock_items").fetchone()[0] == 1
    finally:
        connection.close()


def test_uniqueization_video_with_arbitrary_title_is_published(tmp_path: Path) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    media, sidecar = _pair(
        context,
        sidecar={"type": "video", "language": "ru", "title": "!!!"},
    )
    config = _uniqueization_config()
    uniq = _uniq_payload()

    outcome = _run(context, media, sidecar, config, uniq=uniq)

    assert outcome.status is CubeOutcomeStatus.OK
    assert (context.data_dir / "content" / "general" / "ru" / "clip.mp4").is_file()
    connection = sqlite3.connect(context.data_dir / DB_DIR / DB_FILENAME)
    try:
        assert connection.execute("SELECT COUNT(*) FROM titles").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM stock_uniqueization").fetchone()[0] == 1
    finally:
        connection.close()


def test_uniqueization_publish_writes_provenance_and_stock_rows(tmp_path: Path) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    media_bytes = b"unique video bytes"
    media, sidecar = _pair(
        context,
        media=media_bytes,
        sidecar={"type": "video", "language": "ru", "title": "!!!"},
    )
    uniq = _uniq_payload(media_bytes)
    config = _uniqueization_config()

    outcome = _run(context, media, sidecar, config, uniq=uniq)

    destination_dir = context.data_dir / "content" / "general" / "ru"
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs == {
        "media": str((destination_dir / "clip.mp4").resolve()),
        "sidecar": str((destination_dir / "clip.json").resolve()),
    }
    assert sorted(path.name for path in destination_dir.iterdir()) == ["clip.json", "clip.mp4"]
    assert not list(destination_dir.glob("*.uniq.json"))
    connection = sqlite3.connect(context.data_dir / DB_DIR / DB_FILENAME)
    connection.row_factory = sqlite3.Row
    try:
        manifest = connection.execute("SELECT * FROM content_manifest").fetchone()
        stock = connection.execute("SELECT * FROM stock_items").fetchone()
        uniqueization = connection.execute("SELECT * FROM stock_uniqueization").fetchone()
    finally:
        connection.close()
    assert manifest["origin"] == "uniqueization"
    data = json.loads(manifest["data"])
    assert data["file"] == "clip.mp4"
    assert data["title"] == "!!!"
    for name in (
        "copy_id",
        "copy_index",
        "source_sha256",
        "copy_sha256",
        "engine_profile",
        "engine_version",
        "recipe_version",
        "seed",
        "effects",
        "qc",
        "content_id",
    ):
        assert data[name] == uniq[name]
    assert stock["asset_id"] == manifest["asset_id"]
    assert uniqueization["path"] == "content/general/ru/clip.mp4"
    assert uniqueization["copy_id"] == uniq["copy_id"]
    assert uniqueization["source_sha256"] == uniq["source_sha256"]
    assert uniqueization["copy_index"] == uniq["copy_index"]
    assert uniqueization["copy_sha256"] == uniq["copy_sha256"]
    assert uniqueization["engine_version"] == uniq["engine_version"]
    assert uniqueization["recipe_version"] == uniq["recipe_version"]
    assert uniqueization["seed"] == uniq["seed"]
    assert json.loads(uniqueization["effects"]) == uniq["effects"]
    assert json.loads(uniqueization["qc"]) == uniq["qc"]
    assert uniqueization["created_at"]


def test_uniqueization_reads_the_configured_uniq_input(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(context)
    uniq = _uniq_payload()
    config = _uniqueization_config(uniq_input="provenance")

    missing = _run(context, media, sidecar, config, uniq=uniq)

    assert missing.status is CubeOutcomeStatus.FAILED
    assert not (context.data_dir / "content").exists()
    outcome = _run(context, media, sidecar, config, provenance=uniq)
    assert outcome.status is CubeOutcomeStatus.OK


def test_uniqueization_republish_is_idempotent(tmp_path: Path) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    media, sidecar = _pair(context)
    uniq = _uniq_payload()
    config = _uniqueization_config()
    assert _run(context, media, sidecar, config, uniq=uniq).status is CubeOutcomeStatus.OK
    db_path = context.data_dir / DB_DIR / DB_FILENAME
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        manifest = dict(connection.execute("SELECT * FROM content_manifest").fetchone())
        stock = dict(connection.execute("SELECT * FROM stock_items").fetchone())
        uniqueization = dict(connection.execute("SELECT * FROM stock_uniqueization").fetchone())
        connection.execute(
            "UPDATE stock_items SET delivered_at = ?, request_id = ? WHERE path = ?",
            ("2026-01-02T03:04:05+00:00", "request-7", stock["path"]),
        )
        connection.commit()
    finally:
        connection.close()

    second = _run(context, media, sidecar, config, uniq=uniq)

    assert second.status is CubeOutcomeStatus.OK
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        assert connection.execute("SELECT COUNT(*) FROM content_manifest").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM stock_items").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM stock_uniqueization").fetchone()[0] == 1
        republished_manifest = dict(connection.execute("SELECT * FROM content_manifest").fetchone())
        republished_stock = dict(connection.execute("SELECT * FROM stock_items").fetchone())
        republished_uniqueization = dict(
            connection.execute("SELECT * FROM stock_uniqueization").fetchone()
        )
    finally:
        connection.close()
    assert republished_manifest["asset_id"] == manifest["asset_id"]
    assert republished_manifest["created_at"] == manifest["created_at"]
    assert republished_manifest["data"] == manifest["data"]
    assert republished_stock["asset_id"] == stock["asset_id"]
    assert republished_stock["created_at"] == stock["created_at"]
    assert republished_stock["delivered_at"] == "2026-01-02T03:04:05+00:00"
    assert republished_stock["request_id"] == "request-7"
    assert republished_uniqueization["created_at"] == uniqueization["created_at"]


@pytest.mark.parametrize("seed", [0, 2**63, 2**64 - 1])
def test_uniqueization_provenance_accepts_the_full_uint64_seed(seed: int) -> None:
    provenance = publish_module._parse_uniq_provenance(_uniq_payload(seed=seed))

    assert provenance.seed == seed


@pytest.mark.parametrize(
    "inputs",
    [
        {},
        {"uniq": "not a mapping"},
        {"uniq": {}},
        {"uniq": _uniq_payload(qc_passed=False)},
        {"uniq": _uniq_payload(qc_passed="yes")},
        {"uniq": _uniq_payload(status="failed")},
        {"uniq": {key: value for key, value in _uniq_payload().items() if key != "copy_id"}},
        {"uniq": _uniq_payload(copy_id="")},
        {"uniq": _uniq_payload(copy_index=0)},
        {"uniq": _uniq_payload(copy_index=True)},
        {"uniq": _uniq_payload(copy_index=2**31)},
        {"uniq": _uniq_payload(source_sha256="xyz")},
        {"uniq": _uniq_payload(copy_sha256="0" * 64)},
        {"uniq": _uniq_payload(engine_profile="")},
        {"uniq": _uniq_payload(engine_version=1)},
        {"uniq": _uniq_payload(recipe_version=None)},
        {"uniq": _uniq_payload(seed="7")},
        {"uniq": _uniq_payload(seed=True)},
        {"uniq": _uniq_payload(seed=-1)},
        {"uniq": _uniq_payload(seed=2**64)},
        {"uniq": _uniq_payload(seed=2**70)},
        {"uniq": _uniq_payload(effects=None)},
        {"uniq": _uniq_payload(qc=None)},
        {"uniq": _uniq_payload(content_id={"available": True})},
        {"uniq": _uniq_payload(content_id={"available": 1, "checked": True})},
    ],
)
def test_uniqueization_rejects_bad_provenance_without_side_effects(
    tmp_path: Path,
    inputs: dict[str, Any],
) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    media, sidecar = _pair(context)
    config = _uniqueization_config()

    outcome = _run(context, media, sidecar, config, **inputs)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason
    assert not (context.data_dir / "content").exists()
    db_path = context.data_dir / DB_DIR / DB_FILENAME
    if db_path.exists():
        connection = sqlite3.connect(db_path)
        try:
            for table in ("content_manifest", "stock_items", "stock_uniqueization"):
                assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        finally:
            connection.close()


@pytest.mark.parametrize(
    "error",
    [
        OSError("metadata unavailable"),
        OverflowError("too large for storage"),
        ValueError("bad metadata"),
    ],
)
def test_uniqueization_metadata_failure_rolls_back_files_and_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME
    from content_factory.db import stock as stock_module

    context = _context(tmp_path)
    media, sidecar = _pair(context)
    uniq = _uniq_payload()
    config = _uniqueization_config()

    def fail_upsert(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(stock_module, "upsert_uniqueization", fail_upsert)
    outcome = _run(context, media, sidecar, config, uniq=uniq)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason
    destination_dir = context.data_dir / "content" / "general" / "ru"
    assert not (destination_dir / "clip.mp4").exists()
    assert not (destination_dir / "clip.json").exists()
    connection = sqlite3.connect(context.data_dir / DB_DIR / DB_FILENAME)
    try:
        for table in ("content_manifest", "stock_items", "stock_uniqueization"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    finally:
        connection.close()


def test_generation_origin_does_not_require_uniq_input(tmp_path: Path) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    media, sidecar = _pair(context)
    config = {"type": "video", "niche": "general", "language": "ru"}

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.OK
    connection = sqlite3.connect(context.data_dir / DB_DIR / DB_FILENAME)
    connection.row_factory = sqlite3.Row
    try:
        manifest = connection.execute("SELECT * FROM content_manifest").fetchone()
        assert connection.execute("SELECT COUNT(*) FROM stock_uniqueization").fetchone()[0] == 0
    finally:
        connection.close()
    assert manifest["origin"] == "generation"
    data = json.loads(manifest["data"])
    assert "copy_id" not in data
    assert "engine_profile" not in data


@pytest.mark.parametrize(
    "title",
    [
        "Давай знакомиться ✨",
        "Коротко",
        "К" * 100,
    ],
)
def test_fixed_profile_titles_bypass_generated_quality_rules(
    tmp_path: Path,
    title: str,
) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    make_programmatic_profile(
        context.data_dir,
        "dating",
        "profile_1",
        delivery={"title": {"mode": "fixed", "value": "Давай знакомиться ✨"}},
    )
    media, sidecar = _pair(
        context,
        sidecar={"type": "video", "language": "ru", "title": title},
    )
    config = {
        "type": "video",
        "niche": "dating",
        "language": "ru",
        "profile_id": "dating/profile_1",
    }

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.OK
    connection = sqlite3.connect(context.data_dir / DB_DIR / DB_FILENAME)
    try:
        assert connection.execute("SELECT COUNT(*) FROM titles").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM content_manifest").fetchone()[0] == 1
    finally:
        connection.close()


def test_none_profile_title_is_not_taken_from_sidecar(tmp_path: Path) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    make_programmatic_profile(
        context.data_dir,
        "dating",
        "profile_1",
        delivery={"title": {"mode": "none"}},
    )
    media, sidecar = _pair(
        context,
        sidecar={"type": "video", "language": "ru", "title": "!!!"},
    )
    config = {
        "type": "video",
        "niche": "dating",
        "language": "ru",
        "profile_id": "dating/profile_1",
    }

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.OK
    connection = sqlite3.connect(context.data_dir / DB_DIR / DB_FILENAME)
    try:
        assert connection.execute("SELECT COUNT(*) FROM titles").fetchone()[0] == 0
    finally:
        connection.close()


@pytest.mark.parametrize(
    "delivery",
    [
        {"title": {"mode": "fixed", "value": "Тихий вечерний закат над морем"}},
        {"title": {"mode": "none"}},
    ],
)
def test_fixed_and_none_profiles_publish_same_title_without_titles_rows(
    tmp_path: Path,
    delivery: dict[str, Any],
) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME

    context = _context(tmp_path)
    make_programmatic_profile(context.data_dir, "dating", "profile_1", delivery=delivery)
    config = {
        "type": "video",
        "niche": "dating",
        "language": "ru",
        "profile_id": "dating/profile_1",
    }
    for name in ("first.mp4", "second.mp4"):
        media, sidecar = _pair(
            context,
            media_name=name,
            sidecar={
                "type": "video",
                "language": "ru",
                "title": "Тихий вечерний закат над морем",
            },
        )
        assert _run(context, media, sidecar, config).status is CubeOutcomeStatus.OK
    connection = sqlite3.connect(context.data_dir / DB_DIR / DB_FILENAME)
    try:
        assert connection.execute("SELECT COUNT(*) FROM titles").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM content_manifest").fetchone()[0] == 2
    finally:
        connection.close()


@pytest.mark.parametrize(
    "title",
    [
        "Beautiful evening sunset over sea",
        "Красивый закат https://example.com",
        "Закат",
        "Красивый закат видео",
    ],
)
def test_invalid_generated_title_is_rejected_without_files(tmp_path: Path, title: str) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(
        context,
        sidecar={"type": "video", "language": "ru", "title": title},
    )
    config = {"type": "video", "niche": "general", "language": "ru"}

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert not (context.data_dir / "content").exists()


def test_record_oserror_rolls_back_copied_files_without_legacy_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    from content_factory.constants import DB_DIR, DB_FILENAME
    from content_factory.services.stock.index import sync_stock

    context = _context(tmp_path)
    media, sidecar = _pair(context)
    config = {"type": "video", "niche": "general", "language": "ru"}

    def fail_record(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk unavailable")

    monkeypatch.setattr(publish_module, "_record_published", fail_record)
    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    destination_dir = context.data_dir / "content" / "general" / "ru"
    assert not (destination_dir / "clip.mp4").exists()
    assert not (destination_dir / "clip.json").exists()
    monkeypatch.undo()
    sync_stock(context.data_dir)
    connection = sqlite3.connect(context.data_dir / DB_DIR / DB_FILENAME)
    try:
        assert connection.execute("SELECT COUNT(*) FROM content_manifest").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM stock_items").fetchone()[0] == 0
    finally:
        connection.close()


def test_sync_stock_lock_error_is_database_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from content_factory.db.errors import DatabaseError
    from content_factory.exceptions.errors import LockError
    from content_factory.services.stock import index as stock_index

    def fail_lock(*args: Any, **kwargs: Any) -> Any:
        raise LockError("busy")

    monkeypatch.setattr(stock_index, "locked", fail_lock)
    with pytest.raises(DatabaseError):
        stock_index.sync_stock(tmp_path)


def test_legacy_photo_sidecar_text_only_is_accepted(tmp_path: Path) -> None:
    context = _context(tmp_path)
    make_programmatic_profile(context.data_dir, "dating", "profile_1", profile_type="posts")
    photo, sidecar = _pair(
        context,
        media_name="legacy.jpg",
        media=b"photo",
        sidecar={"text": "Старый формат"},
    )
    config = {
        "type": "photo",
        "niche": "dating",
        "language": "ru",
        "profile_id": "dating/profile_1",
    }

    outcome = _run(context, photo, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.OK
    destination = context.data_dir / "content" / "dating" / "ru" / "legacy.jpg"
    assert json.loads(destination.with_suffix(".json").read_text(encoding="utf-8")) == {
        "text": "Старый формат"
    }


def test_general_photo_without_profile_is_failed_without_writes(tmp_path: Path) -> None:
    context = _context(tmp_path)
    photo, sidecar = _pair(
        context,
        media_name="post.jpg",
        media=b"photo",
        sidecar={"text": "Текст"},
    )
    config = {"type": "photo", "niche": "general", "language": "ru"}

    outcome = _run(context, photo, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "профил" in str(outcome.reason)
    assert not (context.data_dir / "content").exists()


@pytest.mark.parametrize(
    ("sidecar", "fragment"),
    [
        ({"type": "video", "language": "en"}, "язык"),
        ({"type": "photo", "language": "ru", "text": "x"}, "type=video"),
        ({"type": "video", "language": ""}, "язык"),
        ({"title": "Нет типа и языка"}, "type=video"),
        ({"type": "photo", "language": "ru"}, "type=video"),
        ({"type": "video", "language": "ru"}, "title"),
        (
            {
                "type": "video",
                "language": "ru",
                "title": "Красивый вечерний закат над морем",
                "meta": {"x": float("nan")},
            },
            "JSON",
        ),
        (
            {
                "type": "video",
                "language": "ru",
                "title": "Красивый вечерний закат над морем",
                "meta": "not-an-object",
            },
            "meta",
        ),
        (
            {
                "type": "video",
                "language": "ru",
                "title": "Красивый вечерний закат над морем",
                "meta": ["list"],
            },
            "meta",
        ),
        (
            {
                "type": "video",
                "language": "ru",
                "title": "Красивый вечерний закат над морем",
                "meta": 5,
            },
            "meta",
        ),
    ],
)
def test_invalid_video_sidecar_is_failed(
    tmp_path: Path,
    sidecar: dict[str, Any],
    fragment: str,
) -> None:
    context = _context(tmp_path)
    media, sidecar_path = _pair(context, sidecar=sidecar)
    config = {"type": "video", "niche": "general", "language": "ru"}

    outcome = _run(context, media, sidecar_path, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert fragment in str(outcome.reason)
    assert not (context.data_dir / "content").exists()


def test_corrupt_sidecar_and_photo_mismatch_are_failed(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(context, raw_sidecar="{broken")
    config = {"type": "video", "niche": "general", "language": "ru"}
    outcome = _run(context, media, sidecar, config)
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "JSON" in str(outcome.reason)

    media, sidecar = _pair(context, raw_sidecar="[]")
    outcome = _run(context, media, sidecar, config)
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "JSON-объектом" in str(outcome.reason)

    photo_config = {
        "type": "photo",
        "niche": "dating",
        "language": "ru",
        "profile_id": "dating/profile_1",
    }
    photo, photo_sidecar = _pair(
        context,
        media_name="photo.jpg",
        media=b"photo",
        sidecar={"type": "video", "language": "ru", "text": "x"},
    )
    outcome = _run(context, photo, photo_sidecar, photo_config)
    assert outcome.status is CubeOutcomeStatus.FAILED

    photo_sidecar.write_text(json.dumps({"type": "photo", "language": "en", "text": "x"}))
    outcome = _run(context, photo, photo_sidecar, photo_config)
    assert outcome.status is CubeOutcomeStatus.FAILED


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"type": "audio", "niche": "general", "language": "ru"},
        {"type": "video", "niche": "../general", "language": "ru"},
        {"type": "video", "niche": "General", "language": "ru"},
        {"type": "video", "niche": "general", "language": "RU"},
        {"type": "video", "niche": "general", "language": "russian"},
        {"type": "video", "niche": "general", "language": "ru", "profile_id": ""},
        {"type": "video", "niche": "general", "language": "ru", "profile_id": "../x"},
        {"type": "video", "niche": "general", "language": "ru", "profile_id": "profile_0"},
        {"type": "video", "niche": "general", "language": "ru", "profile_id": "a/b/c"},
        {"type": "video", "niche": "general", "language": "ru", "profile_id": "a\\b"},
        {"type": "video", "niche": "general", "language": "ru", "extra": 1},
        {"type": "video", "niche": "general", "language": "ru", "uniq_input": ""},
        {"type": "video", "niche": "general", "language": "ru", "uniq_input": None},
        {"type": "video", "niche": "general", "language": "ru", "uniq_input": 5},
        {"type": "video", "niche": "general"},
        {"type": "video", "niche": "dating", "language": "ru"},
        {"type": "video", "niche": "dating", "profile_id": "dating/profile_1"},
    ],
)
def test_invalid_publish_config_is_permanent(tmp_path: Path, config: dict[str, Any]) -> None:
    context = _context(tmp_path)
    with pytest.raises(CubePermanentError):
        PublishCube().run([], config, context=context)


def test_item_media_and_sidecar_must_form_a_safe_pair(tmp_path: Path) -> None:
    context = _context(tmp_path)
    config = {"type": "video", "niche": "general", "language": "ru"}
    media, sidecar = _pair(context)

    missing_media = (
        PublishCube()
        .run(
            [CubeItem(key="a", inputs={"media": "missing.mp4", "sidecar": sidecar})],
            config,
            context=context,
        )
        .outcomes[0]
    )
    assert missing_media.status is CubeOutcomeStatus.FAILED

    missing_sidecar = _run(context, media, context.work_dir / "missing.json", config)
    assert missing_sidecar.status is CubeOutcomeStatus.FAILED

    other_stem = context.work_dir / "other.json"
    other_stem.write_text(json.dumps({"type": "video", "language": "ru"}), encoding="utf-8")
    assert _run(context, media, other_stem, config).status is CubeOutcomeStatus.FAILED

    nested_sidecar = context.work_dir / "sub" / "clip.json"
    nested_sidecar.parent.mkdir()
    nested_sidecar.write_text(json.dumps({"type": "video", "language": "ru"}), encoding="utf-8")
    assert _run(context, media, nested_sidecar, config).status is CubeOutcomeStatus.FAILED

    wrong_suffix = context.work_dir / "clip.txt"
    wrong_suffix.write_text("{}", encoding="utf-8")
    assert _run(context, media, wrong_suffix, config).status is CubeOutcomeStatus.FAILED

    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"type": "video", "language": "ru"}), encoding="utf-8")
    assert _run(context, media, outside, config).status is CubeOutcomeStatus.FAILED


def test_unsafe_media_filename_and_symlink_escape_are_failed(tmp_path: Path) -> None:
    context = _context(tmp_path)
    config = {"type": "video", "niche": "general", "language": "ru"}
    media, sidecar = _pair(context, media_name="bad\\name.mp4", sidecar_name="bad\\name.json")
    outcome = _run(context, media, sidecar, config)
    assert outcome.status is CubeOutcomeStatus.FAILED

    outside = tmp_path / "outside"
    outside.mkdir()
    (context.data_dir / "content").mkdir()
    (context.data_dir / "content" / "general").symlink_to(outside, target_is_directory=True)
    media, sidecar = _pair(context, media_name="clip.mp4")
    outcome = _run(context, media, sidecar, config)
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert list(outside.iterdir()) == []


def test_symlink_to_another_niche_is_failed_without_writes(tmp_path: Path) -> None:
    context = _context(tmp_path)
    config = {"type": "video", "niche": "general", "language": "ru"}
    content = context.data_dir / "content"
    dating_ru = content / "dating" / "ru"
    dating_ru.mkdir(parents=True)
    (content / "general").symlink_to(content / "dating", target_is_directory=True)
    media, sidecar = _pair(context)

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "симлинк" in str(outcome.reason)
    assert list(dating_ru.iterdir()) == []


@pytest.mark.parametrize("linked_name", ["clip.mp4", "clip.json"])
def test_symlink_existing_destination_file_is_failed(
    tmp_path: Path,
    linked_name: str,
) -> None:
    context = _context(tmp_path)
    config = {"type": "video", "niche": "general", "language": "ru"}
    destination_dir = context.data_dir / "content" / "general" / "ru"
    destination_dir.mkdir(parents=True)
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"victim")
    (destination_dir / linked_name).symlink_to(victim)
    media, sidecar = _pair(context)

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "симлинк" in str(outcome.reason)
    assert victim.read_bytes() == b"victim"
    assert list(destination_dir.iterdir()) == [destination_dir / linked_name]


@pytest.mark.parametrize(
    ("same_sidecar", "same_media"),
    [(True, False), (False, True)],
)
def test_concurrent_publish_keeps_complete_winner_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    same_sidecar: bool,
    same_media: bool,
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    work_a = tmp_path / "work_a"
    work_a.mkdir()
    work_b = tmp_path / "work_b"
    work_b.mkdir()
    context_a = CubeContext(data_dir=data, work_dir=work_a)
    context_b = CubeContext(data_dir=data, work_dir=work_b)
    media_a_bytes = b"media A"
    media_b_bytes = media_a_bytes if same_media else b"media B"
    payload_a = {
        "type": "video",
        "language": "ru",
        "title": (
            "Тихий вечерний закат над морем" if same_sidecar else "Тихий вечерний закат над озером"
        ),
    }
    payload_b = {
        "type": "video",
        "language": "ru",
        "title": (
            "Тихий вечерний закат над морем" if same_sidecar else "Тихий вечерний закат в горах"
        ),
    }
    media_a, sidecar_a = _pair(context_a, media=media_a_bytes, sidecar=payload_a)
    media_b, sidecar_b = _pair(context_b, media=media_b_bytes, sidecar=payload_b)
    config = {"type": "video", "niche": "general", "language": "ru"}

    active = 0
    max_active = 0
    guard = threading.Lock()
    pause = threading.Event()
    original_pair = publish_module._publish_pair

    def tracking_pair(*args: Any, **kwargs: Any) -> Any:
        nonlocal active, max_active
        with guard:
            active += 1
            max_active = max(max_active, active)
        try:
            pause.wait(0.1)
            return original_pair(*args, **kwargs)
        finally:
            with guard:
                active -= 1

    monkeypatch.setattr(publish_module, "_publish_pair", tracking_pair)
    barrier = threading.Barrier(2)
    results: list[Any] = [None, None]

    def worker(index: int, context: CubeContext, media: Path, sidecar: Path) -> None:
        barrier.wait()
        results[index] = _run(context, media, sidecar, config)

    threads = [
        threading.Thread(target=worker, args=(0, context_a, media_a, sidecar_a)),
        threading.Thread(target=worker, args=(1, context_b, media_b, sidecar_b)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert all(not thread.is_alive() for thread in threads)

    assert max_active == 1
    statuses = sorted(outcome.status for outcome in results)
    assert statuses == [CubeOutcomeStatus.FAILED, CubeOutcomeStatus.OK]
    destination = data / "content" / "general" / "ru"
    assert sorted(path.name for path in destination.iterdir()) == ["clip.json", "clip.mp4"]
    winner_index = next(
        index for index, outcome in enumerate(results) if outcome.status is CubeOutcomeStatus.OK
    )
    expected_media = media_a_bytes if winner_index == 0 else media_b_bytes
    expected_title = (
        "Тихий вечерний закат над морем"
        if same_sidecar
        else (
            "Тихий вечерний закат над озером"
            if winner_index == 0
            else "Тихий вечерний закат в горах"
        )
    )
    assert (destination / "clip.mp4").read_bytes() == expected_media
    published = json.loads((destination / "clip.json").read_text(encoding="utf-8"))
    assert published["title"] == expected_title


def test_identical_existing_pair_is_idempotent(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(context)
    config = {"type": "video", "niche": "general", "language": "ru"}

    first = _run(context, media, sidecar, config)
    second = _run(context, media, sidecar, config)

    assert first.status is CubeOutcomeStatus.OK
    assert second.status is CubeOutcomeStatus.OK
    destination = context.data_dir / "content" / "general" / "ru"
    assert sorted(path.name for path in destination.iterdir()) == ["clip.json", "clip.mp4"]


def test_different_existing_sidecar_fails_without_overwrite(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(context)
    destination_dir = context.data_dir / "content" / "general" / "ru"
    destination_dir.mkdir(parents=True)
    existing = destination_dir / "clip.json"
    existing.write_bytes(b"different sidecar")
    config = {"type": "video", "niche": "general", "language": "ru"}

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert existing.read_bytes() == b"different sidecar"
    assert not (destination_dir / "clip.mp4").exists()


def test_different_existing_media_rolls_back_created_sidecar(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(context)
    destination_dir = context.data_dir / "content" / "general" / "ru"
    destination_dir.mkdir(parents=True)
    existing_media = destination_dir / "clip.mp4"
    existing_media.write_bytes(b"different media")
    config = {"type": "video", "niche": "general", "language": "ru"}

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert existing_media.read_bytes() == b"different media"
    assert not (destination_dir / "clip.json").exists()
    assert sorted(path.name for path in destination_dir.iterdir()) == ["clip.mp4"]
    assert not [path for path in destination_dir.iterdir() if path.name.endswith(".tmp")]


def test_second_write_failure_rolls_back_first_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(context)
    config = {"type": "video", "niche": "general", "language": "ru"}
    expected_media = context.data_dir / "content" / "general" / "ru" / "clip.mp4"
    original = publish_module._place

    def failing_media_place(source: Path, destination: Path) -> Any:
        if destination == expected_media.resolve():
            raise publish_module._PublishItemError("сбой записи медиа")
        return original(source, destination)

    monkeypatch.setattr(publish_module, "_place", failing_media_place)
    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "сбой записи медиа" in str(outcome.reason)
    destination_dir = context.data_dir / "content" / "general" / "ru"
    assert list(destination_dir.iterdir()) == []


def test_oserror_on_second_place_rolls_back_first_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(context)
    config = {"type": "video", "niche": "general", "language": "ru"}
    expected_media = context.data_dir / "content" / "general" / "ru" / "clip.mp4"
    original = publish_module._place

    def failing_media_place(source: Path, destination: Path) -> Any:
        if destination == expected_media.resolve():
            raise OSError("disk full")
        return original(source, destination)

    monkeypatch.setattr(publish_module, "_place", failing_media_place)
    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    destination_dir = context.data_dir / "content" / "general" / "ru"
    assert list(destination_dir.iterdir()) == []


def test_mkstemp_failure_on_second_file_rolls_back_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(context)
    config = {"type": "video", "niche": "general", "language": "ru"}
    original = publish_module.tempfile.mkstemp
    calls = 0

    def failing_mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("no space left")
        return original(*args, **kwargs)

    monkeypatch.setattr(publish_module.tempfile, "mkstemp", failing_mkstemp)
    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    destination_dir = context.data_dir / "content" / "general" / "ru"
    assert list(destination_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("config_type", "media_name", "sidecar_payload"),
    [
        ("video", "post.jpg", {"type": "video", "language": "ru"}),
        ("video", "clip.gif", {"type": "video", "language": "ru"}),
        (
            "photo",
            "clip.mp4",
            {"type": "photo", "language": "ru", "text": "Текст"},
        ),
    ],
)
def test_media_extension_must_match_config_type(
    tmp_path: Path,
    config_type: str,
    media_name: str,
    sidecar_payload: dict[str, Any],
) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(context, media_name=media_name, sidecar=sidecar_payload)
    config = {
        "type": config_type,
        "niche": "general" if config_type == "video" else "dating",
        "language": "ru",
        "profile_id": "dating/profile_1",
    }

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "расширение" in str(outcome.reason)
    assert not (context.data_dir / "content").exists()


def test_duplicate_item_keys_are_permanent(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(context)
    item = CubeItem(key="dup", inputs={"media": media, "sidecar": sidecar})
    config = {"type": "video", "niche": "general", "language": "ru"}
    with pytest.raises(CubePermanentError):
        PublishCube().run([item, item], config, context=context)


def test_publish_config_must_be_a_mapping(tmp_path: Path) -> None:
    context = _context(tmp_path)

    with pytest.raises(CubePermanentError, match="должен быть словарём"):
        PublishCube().run([], [], context=context)  # type: ignore[arg-type]


def test_unreadable_sidecar_and_wrong_photo_text_type_are_failed(tmp_path: Path) -> None:
    context = _context(tmp_path)
    config = {"type": "video", "niche": "general", "language": "ru"}
    media, sidecar = _pair(context)
    sidecar.write_bytes(b"\xff\xfe")
    assert _run(context, media, sidecar, config).status is CubeOutcomeStatus.FAILED

    photo_config = {
        "type": "photo",
        "niche": "dating",
        "language": "ru",
        "profile_id": "dating/profile_1",
    }
    photo, photo_sidecar = _pair(
        context,
        media_name="photo.jpg",
        media=b"photo",
        sidecar={"type": "photo", "language": "ru", "text": 5},
    )
    outcome = _run(context, photo, photo_sidecar, photo_config)
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "text" in str(outcome.reason)


def test_media_without_suffix_is_failed(tmp_path: Path) -> None:
    context = _context(tmp_path)
    config = {"type": "video", "niche": "general", "language": "ru"}
    media, sidecar = _pair(context, media_name="clip", sidecar={"type": "video", "language": "ru"})

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "расширения" in str(outcome.reason)


def test_symlinked_content_root_is_failed(tmp_path: Path) -> None:
    context = _context(tmp_path)
    config = {"type": "video", "niche": "general", "language": "ru"}
    media, sidecar = _pair(context)
    (context.data_dir / "content").symlink_to(tmp_path / "elsewhere", target_is_directory=True)

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "симлинком" in str(outcome.reason)


def test_occupied_destination_and_unwritable_lock_dir_are_failed(tmp_path: Path) -> None:
    context = _context(tmp_path)
    config = {"type": "video", "niche": "general", "language": "ru"}
    media, sidecar = _pair(context)
    destination = context.data_dir / "content" / "general" / "ru" / "clip.mp4"
    destination.mkdir(parents=True)

    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "занято не файлом" in str(outcome.reason)
    assert not destination.with_suffix(".json").exists()

    shutil.rmtree(context.data_dir / "db")
    (context.data_dir / "db").write_text("not a directory", encoding="utf-8")
    outcome = _run(context, media, sidecar, config)

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "lock-файл" in str(outcome.reason)
