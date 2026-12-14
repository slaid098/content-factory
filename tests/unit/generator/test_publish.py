"""Idempotent publication of finished videos and photo pairs."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from tests.unit.generator.helpers import fixture_profile

from content_factory.db.connection import connect
from content_factory.db.manifest import ORIGIN_GENERATION, ORIGIN_UNIQUEIZATION
from content_factory.db.stock import get_uniqueization, load_uniqueization
from content_factory.exceptions.generator import GeneratorError
from content_factory.schemas.stock.uniqueization import Uniqueization, copy_id_for
from content_factory.services.generator import publish

_NAME = "dating_profile_2_20260101T000000Z_001"
_COPY_ID = "a" * 64


def _stock(tmp_path: Path, name: str) -> Path:
    return tmp_path / "content" / "dating" / "ru" / name


def _video(tmp_path: Path) -> tuple[Path, Path]:
    profile = fixture_profile(tmp_path / "profiles")
    final = tmp_path / "generated" / "final" / f"{_NAME}.mp4"
    final.parent.mkdir(parents=True)
    final.write_bytes(b"final-video")
    return profile, final


def test_publishing_the_same_video_twice_is_accepted(tmp_path: Path) -> None:
    profile, final = _video(tmp_path)

    first = publish.publish_stock(profile, final, tmp_path)
    second = publish.publish_stock(profile, final, tmp_path)

    assert first == second == _stock(tmp_path, f"{_NAME}.mp4")
    assert first.read_bytes() == b"final-video"
    assert list(first.parent.iterdir()) == [first]
    assert final.is_file()


def test_existing_video_with_other_content_is_an_error(tmp_path: Path) -> None:
    profile, final = _video(tmp_path)
    destination = _stock(tmp_path, f"{_NAME}.mp4")
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"someone else")

    with pytest.raises(GeneratorError, match="положить в сток"):
        publish.publish_stock(profile, final, tmp_path)

    assert destination.read_bytes() == b"someone else"


def test_publishing_a_photo_pair_twice_creates_no_duplicates(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    final = tmp_path / "generated" / "final" / f"{_NAME}.jpg"
    final.parent.mkdir(parents=True)
    final.write_bytes(b"jpeg")
    sidecar = final.with_suffix(".json")
    sidecar.write_text('{"text": "Текст"}', encoding="utf-8")

    first = publish.publish_photo(profile, final, tmp_path)
    second = publish.publish_photo(profile, final, tmp_path)

    assert first == second == _stock(tmp_path, f"{_NAME}.jpg")
    assert first.read_bytes() == b"jpeg"
    assert first.with_suffix(".json").read_text(encoding="utf-8") == '{"text": "Текст"}'
    assert sorted(path.name for path in first.parent.iterdir()) == [
        f"{_NAME}.jpg",
        f"{_NAME}.json",
    ]


def test_restart_between_the_text_and_the_photo_finishes_the_pair(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    final = tmp_path / "generated" / "final" / f"{_NAME}.jpg"
    final.parent.mkdir(parents=True)
    final.write_bytes(b"jpeg")
    sidecar = final.with_suffix(".json")
    sidecar.write_text('{"text": "Текст"}', encoding="utf-8")
    published_text = _stock(tmp_path, f"{_NAME}.json")
    published_text.parent.mkdir(parents=True)
    published_text.write_text('{"text": "Текст"}', encoding="utf-8")
    photo = _stock(tmp_path, f"{_NAME}.jpg")
    assert not photo.exists()

    destination = publish.publish_photo(profile, final, tmp_path)

    assert destination == photo
    assert photo.read_bytes() == b"jpeg"
    assert published_text.read_text(encoding="utf-8") == '{"text": "Текст"}'


def test_photo_with_other_content_at_the_stock_keeps_the_published_text(
    tmp_path: Path,
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    final = tmp_path / "generated" / "final" / f"{_NAME}.jpg"
    final.parent.mkdir(parents=True)
    final.write_bytes(b"jpeg")
    sidecar = final.with_suffix(".json")
    sidecar.write_text('{"text": "Текст"}', encoding="utf-8")
    photo = _stock(tmp_path, f"{_NAME}.jpg")
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"someone else")
    text = _stock(tmp_path, f"{_NAME}.json")
    text.write_text('{"text": "Текст"}', encoding="utf-8")

    with pytest.raises(GeneratorError, match="положить в сток"):
        publish.publish_photo(profile, final, tmp_path)

    assert photo.read_bytes() == b"someone else"
    assert text.read_text(encoding="utf-8") == '{"text": "Текст"}'


def _uniqueization(
    *,
    copy_id: str = _COPY_ID,
    source_sha256: str = "b" * 64,
    copy_index: int = 1,
) -> Uniqueization:
    return Uniqueization(
        copy_id=copy_id,
        source_sha256=source_sha256,
        copy_index=copy_index,
        engine_version="0.2.0",
        recipe_version="recipe-1",
        seed=17,
        effects=[{"name": "grain", "opacity": 0.1}],
        qc={"passed": True, "checks": {"frames": 12}},
    )


def _stock_db(tmp_path: Path) -> Path:
    return tmp_path / "db" / "db.sqlite3"


def _manifest(tmp_path: Path, path: str) -> dict[str, object]:
    connection = connect(_stock_db(tmp_path))
    try:
        row = connection.execute(
            """
            SELECT content_id, asset_sha256, profile_id, profile_type, method, theme,
                   language, content_type, origin, created_at, expires_at, data
            FROM content_manifest WHERE path = ?
            """,
            (path,),
        ).fetchone()
        assert row is not None
        return {
            "content_id": str(row["content_id"]),
            "asset_sha256": str(row["asset_sha256"]),
            "profile_id": row["profile_id"],
            "profile_type": row["profile_type"],
            "method": row["method"],
            "theme": str(row["theme"]),
            "language": str(row["language"]),
            "content_type": str(row["content_type"]),
            "origin": str(row["origin"]),
            "created_at": str(row["created_at"]),
            "expires_at": str(row["expires_at"]),
            "data": str(row["data"]),
        }
    finally:
        connection.close()


def test_generation_publication_writes_a_manifest(tmp_path: Path) -> None:
    profile, final = _video(tmp_path)
    path = f"content/dating/ru/{_NAME}.mp4"

    publish.publish_stock(profile, final, tmp_path)

    manifest = _manifest(tmp_path, path)
    assert UUID(str(manifest["content_id"])).version == 4
    assert manifest["asset_sha256"] == hashlib.sha256(b"final-video").hexdigest()
    assert manifest["profile_id"] == "dating/profile_2"
    assert manifest["profile_type"] == "shorts"
    assert manifest["method"] == "generation"
    assert manifest["theme"] == "dating"
    assert manifest["language"] == "ru"
    assert manifest["content_type"] == "video"
    assert manifest["origin"] == ORIGIN_GENERATION
    assert manifest["data"] == '{"file":"' + f"{_NAME}.mp4" + '"}'
    created = datetime.fromisoformat(str(manifest["created_at"]))
    expires = datetime.fromisoformat(str(manifest["expires_at"]))
    assert expires - created == timedelta(days=180)


def test_repeated_generation_publication_keeps_the_manifest_identity(
    tmp_path: Path,
) -> None:
    profile, final = _video(tmp_path)
    path = f"content/dating/ru/{_NAME}.mp4"

    publish.publish_stock(profile, final, tmp_path)
    first = _manifest(tmp_path, path)
    publish.publish_stock(profile, final, tmp_path)
    second = _manifest(tmp_path, path)

    assert second["content_id"] == first["content_id"]
    assert second["created_at"] == first["created_at"]
    assert second["expires_at"] == first["expires_at"]


def test_photo_publication_hashes_the_sidecar_and_stores_parameters(
    tmp_path: Path,
) -> None:
    profile = fixture_profile(
        tmp_path / "profiles",
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo", "qa": ["image"]}],
    )
    final = tmp_path / "generated" / "final" / f"{_NAME}.jpg"
    final.parent.mkdir(parents=True)
    final.write_bytes(b"jpeg")
    sidecar = final.with_suffix(".json")
    sidecar.write_text('{"text": "Текст"}', encoding="utf-8")

    publish.publish_photo(profile, final, tmp_path)

    manifest = _manifest(tmp_path, f"content/dating/ru/{_NAME}.jpg")
    assert manifest["content_type"] == "photo"
    assert manifest["origin"] == ORIGIN_GENERATION
    assert manifest["asset_sha256"] == hashlib.sha256(b"jpeg").hexdigest()
    assert manifest["data"] == (
        '{"file":"' + f"{_NAME}.jpg" + '",'
        f'"height":896,"sidecar_sha256":"{hashlib.sha256(sidecar.read_bytes()).hexdigest()}",'
        '"width":512}'
    )


def test_publish_stock_records_uniqueization_metadata(tmp_path: Path) -> None:
    profile, final = _video(tmp_path)
    path = f"content/dating/ru/{_NAME}.mp4"

    destination = publish.publish_stock(
        profile,
        final,
        tmp_path,
        uniqueization=_uniqueization(),
    )

    stored = load_uniqueization(_stock_db(tmp_path), [path])
    manifest = _manifest(tmp_path, path)
    assert destination == _stock(tmp_path, f"{_NAME}.mp4")
    assert stored[path].copy_id == _COPY_ID
    assert stored[path].source_sha256 == "b" * 64
    assert stored[path].copy_index == 1
    assert stored[path].copy_sha256 == hashlib.sha256(b"final-video").hexdigest()
    assert stored[path].effects == [{"name": "grain", "opacity": 0.1}]
    assert stored[path].qc == {"passed": True, "checks": {"frames": 12}}
    assert manifest["origin"] == ORIGIN_UNIQUEIZATION
    assert manifest["asset_sha256"] == hashlib.sha256(b"final-video").hexdigest()
    assert '"copy_id":"' + _COPY_ID + '"' in str(manifest["data"])
    assert '"copy_index":1' in str(manifest["data"])
    assert '"engine_version":"0.2.0"' in str(manifest["data"])
    assert '"recipe_version":"recipe-1"' in str(manifest["data"])
    assert '"seed":17' in str(manifest["data"])


def test_repeated_publication_keeps_one_metadata_row_and_the_same_copy_id(
    tmp_path: Path,
) -> None:
    profile, final = _video(tmp_path)
    path = f"content/dating/ru/{_NAME}.mp4"

    publish.publish_stock(profile, final, tmp_path, uniqueization=_uniqueization())
    connection = connect(_stock_db(tmp_path))
    try:
        first = get_uniqueization(connection, path)
    finally:
        connection.close()
    publish.publish_stock(profile, final, tmp_path, uniqueization=_uniqueization())
    connection = connect(_stock_db(tmp_path))
    try:
        second = get_uniqueization(connection, path)
        count = connection.execute("SELECT COUNT(*) FROM stock_uniqueization").fetchone()
    finally:
        connection.close()

    assert first is not None and second is not None
    assert count is not None and count[0] == 1
    assert second.copy_id == first.copy_id
    assert second.created_at == first.created_at


def test_failed_publication_leaves_no_metadata_for_a_new_stock_path(
    tmp_path: Path,
) -> None:
    profile, final = _video(tmp_path)
    destination = _stock(tmp_path, f"{_NAME}.mp4")
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"someone else")
    path = f"content/dating/ru/{_NAME}.mp4"

    with pytest.raises(GeneratorError, match="положить в сток"):
        publish.publish_stock(profile, final, tmp_path, uniqueization=_uniqueization())

    connection = connect(_stock_db(tmp_path))
    try:
        assert get_uniqueization(connection, path) is None
    finally:
        connection.close()


def test_generation_publication_writes_no_uniqueization_metadata(tmp_path: Path) -> None:
    profile, final = _video(tmp_path)

    publish.publish_stock(profile, final, tmp_path)

    connection = connect(_stock_db(tmp_path))
    try:
        count = connection.execute("SELECT COUNT(*) FROM stock_uniqueization").fetchone()
    finally:
        connection.close()

    assert count is not None and count[0] == 0
    assert _manifest(tmp_path, f"content/dating/ru/{_NAME}.mp4")["origin"] == ORIGIN_GENERATION


def test_copy_id_is_stable_and_distinguishes_profile_source_and_copy() -> None:
    base = copy_id_for("dating/profile_1", "b" * 64, 1, "0.2.0", "recipe-1")

    assert base == copy_id_for("dating/profile_1", "b" * 64, 1, "0.2.0", "recipe-1")
    assert base != copy_id_for("dating/profile_2", "b" * 64, 1, "0.2.0", "recipe-1")
    assert base != copy_id_for("dating/profile_1", "c" * 64, 1, "0.2.0", "recipe-1")
    assert base != copy_id_for("dating/profile_1", "b" * 64, 2, "0.2.0", "recipe-1")
    assert base != copy_id_for("dating/profile_1", "b" * 64, 1, "0.3.0", "recipe-1")
    assert base != copy_id_for("dating/profile_1", "b" * 64, 1, "0.2.0", "recipe-2")
