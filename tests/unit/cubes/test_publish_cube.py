"""Local publish cube: stock pair publication, invariants and rollback."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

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
            {"type": "video", "language": "ru", "title": "Название"} if sidecar is None else sidecar
        )
        sidecar_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return media_path, sidecar_path


def _run(
    context: CubeContext,
    media: Path,
    sidecar: Path,
    config: dict[str, Any],
) -> Any:
    item = CubeItem(key="a", inputs={"media": media, "sidecar": sidecar})
    return PublishCube().run([item], config, context=context).outcomes[0]


def test_general_video_publishes_pair_with_mode_and_sidecar(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media, sidecar = _pair(
        context,
        sidecar={
            "type": "video",
            "language": "ru",
            "profile_id": "dating/profile_1",
            "title": "Заголовок",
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

    video, video_sidecar = _pair(context, media_name="dated.mp4", media=b"video")
    video_config = {**config, "type": "video"}
    video_outcome = _run(context, video, video_sidecar, video_config)
    assert video_outcome.status is CubeOutcomeStatus.OK
    assert (context.data_dir / "content" / "dating" / "ru" / "dated.mp4").is_file()


def test_legacy_photo_sidecar_text_only_is_accepted(tmp_path: Path) -> None:
    context = _context(tmp_path)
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
        ({"type": "video", "language": "ru", "meta": {"x": float("nan")}}, "JSON"),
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

    photo_sidecar.write_text(json.dumps({"type": "photo", "language": "ru", "text": " "}))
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
        {"type": "video", "niche": "general"},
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
