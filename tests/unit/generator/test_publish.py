"""Idempotent publication of finished videos and photo pairs."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from tests.unit.generator.helpers import fixture_profile

from content_factory.db.connection import connect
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
    assert destination == _stock(tmp_path, f"{_NAME}.mp4")
    assert stored[path].copy_id == _COPY_ID
    assert stored[path].source_sha256 == "b" * 64
    assert stored[path].copy_index == 1
    assert stored[path].copy_sha256 == hashlib.sha256(b"final-video").hexdigest()
    assert stored[path].effects == [{"name": "grain", "opacity": 0.1}]
    assert stored[path].qc == {"passed": True, "checks": {"frames": 12}}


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


def test_legacy_publication_writes_no_metadata(tmp_path: Path) -> None:
    profile, final = _video(tmp_path)

    publish.publish_stock(profile, final, tmp_path)

    connection = connect(_stock_db(tmp_path))
    try:
        count = connection.execute("SELECT COUNT(*) FROM stock_uniqueization").fetchone()
    finally:
        connection.close()

    assert count is not None and count[0] == 0


def test_copy_id_is_stable_and_distinguishes_profile_source_and_copy() -> None:
    base = copy_id_for("dating/profile_1", "b" * 64, 1, "0.2.0", "recipe-1")

    assert base == copy_id_for("dating/profile_1", "b" * 64, 1, "0.2.0", "recipe-1")
    assert base != copy_id_for("dating/profile_2", "b" * 64, 1, "0.2.0", "recipe-1")
    assert base != copy_id_for("dating/profile_1", "c" * 64, 1, "0.2.0", "recipe-1")
    assert base != copy_id_for("dating/profile_1", "b" * 64, 2, "0.2.0", "recipe-1")
    assert base != copy_id_for("dating/profile_1", "b" * 64, 1, "0.3.0", "recipe-1")
    assert base != copy_id_for("dating/profile_1", "b" * 64, 1, "0.2.0", "recipe-2")
