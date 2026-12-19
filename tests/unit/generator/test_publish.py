"""Idempotent publication of finished videos and photo pairs."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from tests.unit.generator.helpers import fixture_profile

from content_factory.db import generator_runs
from content_factory.db.connection import connect
from content_factory.db.generator_prompts import save_prompt
from content_factory.db.manifest import (
    ORIGIN_GENERATION,
    ORIGIN_UNIQUEIZATION,
    ensure_asset,
)
from content_factory.db.stock import get_uniqueization, load_uniqueization
from content_factory.exceptions.generator import GeneratorError
from content_factory.schemas.generator.journal import JournalPlanItem
from content_factory.schemas.generator.prompt import PromptProvenance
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
    source_path: str = "",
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
        source_path=source_path,
    )


def _stock_db(tmp_path: Path) -> Path:
    return tmp_path / "db" / "db.sqlite3"


def _manifest(tmp_path: Path, path: str) -> dict[str, object]:
    connection = connect(_stock_db(tmp_path))
    try:
        row = connection.execute(
            """
            SELECT asset_id, asset_sha256, profile_id, profile_type, method, theme,
                   language, content_type, origin, created_at, expires_at, data
            FROM content_manifest WHERE path = ?
            """,
            (path,),
        ).fetchone()
        assert row is not None
        return {
            "asset_id": str(row["asset_id"]),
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
    assert UUID(str(manifest["asset_id"])).version == 4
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

    assert second["asset_id"] == first["asset_id"]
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


def test_generation_manifest_uses_the_accepted_attempt_prompt(tmp_path: Path) -> None:
    profile, final = _video(tmp_path)
    item = SimpleNamespace(run_id="run-1", profile="dating/profile_2", file=f"{_NAME}.mp4")
    connection = connect(_stock_db(tmp_path))
    try:
        generator_runs.insert_run(
            connection,
            run_id="run-1",
            profiles=("dating/profile_2",),
            count=1,
            content_type="video",
            now="2026-01-01T00:00:00+00:00",
        )
        generator_runs.insert_plan(
            connection,
            "run-1",
            [
                JournalPlanItem(
                    profile="dating/profile_2",
                    file=f"{_NAME}.mp4",
                    producer="vast",
                    type="video",
                    look_id="c01",
                    seed=7,
                    frames=119,
                )
            ],
            "2026-01-01T00:00:00+00:00",
        )
        generator_runs.mark_submitted(
            connection,
            run_id="run-1",
            profile="dating/profile_2",
            file=f"{_NAME}.mp4",
            prompt_id="prompt-2",
            attempt=2,
            server_id=None,
            now="2026-01-01T00:00:00+00:00",
        )
        save_prompt(
            connection,
            PromptProvenance(
                run_id="run-1",
                profile="dating/profile_2",
                file=f"{_NAME}.mp4",
                attempt=1,
                prompt_id="prompt-1",
                look_id="c01",
                prompt="rejected first scene",
                negative_prompt="old negative",
                seed=11,
                created_at="2026-01-01T00:00:00+00:00",
            ),
        )
        save_prompt(
            connection,
            PromptProvenance(
                run_id="run-1",
                profile="dating/profile_2",
                file=f"{_NAME}.mp4",
                attempt=2,
                prompt_id="prompt-2",
                look_id="c01",
                prompt="accepted expanded scene",
                negative_prompt="blurry, low quality",
                seed=4242,
                created_at="2026-01-01T00:00:01+00:00",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    publish.publish_stock(profile, final, tmp_path, item=item)  # type: ignore[arg-type]

    data = json.loads(str(_manifest(tmp_path, f"content/dating/ru/{_NAME}.mp4")["data"]))
    assert data == {
        "file": f"{_NAME}.mp4",
        "run_id": "run-1",
        "look_id": "c01",
        "seed": 7,
        "prompt_id": "prompt-2",
        "scene_prompt": "accepted expanded scene",
        "attempt": 2,
        "attempt_seed": 4242,
        "negative_prompt": "blurry, low quality",
    }


def test_generation_manifest_omits_an_empty_negative_prompt(tmp_path: Path) -> None:
    profile, final = _video(tmp_path)
    item = SimpleNamespace(run_id="run-1", profile="dating/profile_2", file=f"{_NAME}.mp4")
    connection = connect(_stock_db(tmp_path))
    try:
        generator_runs.insert_run(
            connection,
            run_id="run-1",
            profiles=("dating/profile_2",),
            count=1,
            content_type="video",
            now="2026-01-01T00:00:00+00:00",
        )
        generator_runs.insert_plan(
            connection,
            "run-1",
            [
                JournalPlanItem(
                    profile="dating/profile_2",
                    file=f"{_NAME}.mp4",
                    producer="vast",
                    type="video",
                    look_id="c01",
                    seed=7,
                    frames=119,
                )
            ],
            "2026-01-01T00:00:00+00:00",
        )
        generator_runs.mark_submitted(
            connection,
            run_id="run-1",
            profile="dating/profile_2",
            file=f"{_NAME}.mp4",
            prompt_id="prompt-1",
            attempt=1,
            server_id=None,
            now="2026-01-01T00:00:00+00:00",
        )
        save_prompt(
            connection,
            PromptProvenance(
                run_id="run-1",
                profile="dating/profile_2",
                file=f"{_NAME}.mp4",
                attempt=1,
                prompt_id="prompt-1",
                look_id="c01",
                prompt="scene without negative",
                negative_prompt=None,
                seed=77,
                created_at="2026-01-01T00:00:00+00:00",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    publish.publish_stock(profile, final, tmp_path, item=item)  # type: ignore[arg-type]

    data = json.loads(str(_manifest(tmp_path, f"content/dating/ru/{_NAME}.mp4")["data"]))
    assert data["scene_prompt"] == "scene without negative"
    assert data["attempt"] == 1
    assert data["attempt_seed"] == 77
    assert "negative_prompt" not in data


def test_generation_manifest_without_a_prompt_row_keeps_the_old_fields(
    tmp_path: Path,
) -> None:
    profile, final = _video(tmp_path)
    item = SimpleNamespace(run_id="run-1", profile="dating/profile_2", file=f"{_NAME}.mp4")

    publish.publish_stock(profile, final, tmp_path, item=item)  # type: ignore[arg-type]

    data = json.loads(str(_manifest(tmp_path, f"content/dating/ru/{_NAME}.mp4")["data"]))
    assert data == {"file": f"{_NAME}.mp4", "run_id": "run-1"}


def test_uniq_manifest_records_source_asset_id_only_when_source_exists(
    tmp_path: Path,
) -> None:
    profile, final = _video(tmp_path)
    path = f"content/dating/ru/{_NAME}.mp4"
    source_path = "sources/ru/uniq_shorts_ru/clip_01.mp4"
    source_sha = "b" * 64
    connection = connect(_stock_db(tmp_path))
    try:
        source = ensure_asset(
            connection,
            source_path,
            asset_sha256=source_sha,
            theme="uniq",
            language="ru",
            content_type="video",
            origin=ORIGIN_GENERATION,
            data={"file": "clip_01.mp4", "scene_prompt": "source scene"},
        )
        connection.commit()
        source_asset_id = source.asset_id
    finally:
        connection.close()

    uniqueization = _uniqueization(source_sha256=source_sha, source_path=source_path)
    publish.publish_stock(profile, final, tmp_path, uniqueization=uniqueization)
    publish.publish_stock(profile, final, tmp_path, uniqueization=uniqueization)

    data = json.loads(str(_manifest(tmp_path, path)["data"]))
    assert data["source_asset_id"] == source_asset_id


def test_uniq_manifest_omits_source_asset_id_without_a_source_manifest(
    tmp_path: Path,
) -> None:
    profile, final = _video(tmp_path)
    path = f"content/dating/ru/{_NAME}.mp4"

    publish.publish_stock(
        profile,
        final,
        tmp_path,
        uniqueization=_uniqueization(
            source_sha256="b" * 64,
            source_path="sources/ru/uniq_shorts_ru/missing.mp4",
        ),
    )

    data = json.loads(str(_manifest(tmp_path, path)["data"]))
    assert "source_asset_id" not in data


def test_uniq_manifest_omits_source_asset_id_for_an_expired_source_manifest(
    tmp_path: Path,
) -> None:
    profile, final = _video(tmp_path)
    path = f"content/dating/ru/{_NAME}.mp4"
    source_path = "sources/ru/uniq_shorts_ru/clip_01.mp4"
    source_sha = "b" * 64
    connection = connect(_stock_db(tmp_path))
    try:
        ensure_asset(
            connection,
            source_path,
            asset_sha256=source_sha,
            theme="uniq",
            language="ru",
            content_type="video",
            origin=ORIGIN_GENERATION,
            data={"file": "clip_01.mp4"},
            created_at=(datetime.now(UTC) - timedelta(days=181)).isoformat(),
        )
        connection.commit()
    finally:
        connection.close()

    publish.publish_stock(
        profile,
        final,
        tmp_path,
        uniqueization=_uniqueization(source_sha256=source_sha, source_path=source_path),
    )

    data = json.loads(str(_manifest(tmp_path, path)["data"]))
    assert "source_asset_id" not in data


def test_copy_id_is_stable_and_distinguishes_profile_source_and_copy() -> None:
    base = copy_id_for("dating/profile_1", "b" * 64, 1, "0.2.0", "recipe-1")

    assert base == copy_id_for("dating/profile_1", "b" * 64, 1, "0.2.0", "recipe-1")
    assert base != copy_id_for("dating/profile_2", "b" * 64, 1, "0.2.0", "recipe-1")
    assert base != copy_id_for("dating/profile_1", "c" * 64, 1, "0.2.0", "recipe-1")
    assert base != copy_id_for("dating/profile_1", "b" * 64, 2, "0.2.0", "recipe-1")
    assert base != copy_id_for("dating/profile_1", "b" * 64, 1, "0.3.0", "recipe-1")
    assert base != copy_id_for("dating/profile_1", "b" * 64, 1, "0.2.0", "recipe-2")
