"""Local sidecar cube: schema, atomic writes and payload compatibility."""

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
from content_factory.services.cubes import SidecarCube, _local


def _context(tmp_path: Path) -> CubeContext:
    work = tmp_path / "work"
    data = tmp_path / "data"
    work.mkdir()
    data.mkdir()
    return CubeContext(data_dir=data, work_dir=work)


def _media(context: CubeContext, name: str = "clip.mp4") -> Path:
    path = context.work_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"media")
    return path


def _run(
    context: CubeContext,
    inputs: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> Any:
    item = CubeItem(key="a", inputs=inputs)
    return SidecarCube().run([item], config or {}, context=context).outcomes[0]


def test_video_payload_preserves_all_fields_and_writes_sidecar(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media = _media(context)
    payload = {
        "type": "video",
        "language": "ru",
        "profile_id": "dating/profile_1",
        "title": "Название",
        "text": "Описание",
        "meta": {"run_id": "run-1", "judge": {"score": 85}},
        "extra": [1, {"nested": True}],
    }

    outcome = _run(context, {"media": media, "payload": payload})

    sidecar = context.work_dir / "clip.json"
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs == {"sidecar": str(sidecar.resolve())}
    assert json.loads(sidecar.read_text(encoding="utf-8")) == payload
    assert sidecar.stat().st_mode & 0o777 == 0o644


def test_photo_payload_compatibility_and_legacy_text_shape(tmp_path: Path) -> None:
    context = _context(tmp_path)
    photo = _media(context, "nested/post.jpg")
    outcome = _run(
        context,
        {
            "media": photo,
            "payload": {"type": "photo", "language": "ru", "text": "Текст поста"},
        },
    )
    assert outcome.status is CubeOutcomeStatus.OK
    sidecar = photo.with_suffix(".json")
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {
        "type": "photo",
        "language": "ru",
        "text": "Текст поста",
    }

    legacy_outcome = _run(context, {"media": photo, "payload": {"text": "Без типа"}})
    assert legacy_outcome.status is CubeOutcomeStatus.FAILED
    assert legacy_outcome.reason
    assert json.loads(sidecar.read_text(encoding="utf-8"))["text"] == "Текст поста"


def test_payload_can_come_from_config_fields_and_inputs(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media = _media(context)
    config = {"fields": {"type": "video", "language": "ru", "title": "Из конфига"}}

    outcome = _run(context, {"media": media, "profile_id": "dating/profile_1"}, config)
    assert outcome.status is CubeOutcomeStatus.OK
    sidecar = media.with_suffix(".json")
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {
        "type": "video",
        "language": "ru",
        "title": "Из конфига",
        "profile_id": "dating/profile_1",
    }

    override = _run(
        context,
        {"media": media, "payload": {"type": "video", "language": "en", "text": "x"}},
        {"fields": {"title": "Не должно остаться"}},
    )
    assert override.status is CubeOutcomeStatus.OK
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {
        "type": "video",
        "language": "en",
        "text": "x",
        "title": "Не должно остаться",
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "photo", "language": "ru"},
        {"type": "photo", "language": "ru", "text": ""},
    ],
)
def test_photo_without_text_is_accepted(tmp_path: Path, payload: dict[str, object]) -> None:
    context = _context(tmp_path)
    media = _media(context)

    outcome = _run(context, {"media": media, "payload": payload})

    assert outcome.status is CubeOutcomeStatus.OK


@pytest.mark.parametrize(
    "payload",
    [
        "not object",
        ["list"],
        {"language": "ru"},
        {"type": "audio", "language": "ru"},
        {"type": "video", "language": "   "},
        {"type": "photo", "language": "ru", "text": 5},
        {"type": "video", "language": "ru", "meta": {"x": float("nan")}},
        {"type": "video", "language": "ru", "meta": "not-an-object"},
        {"type": "video", "language": "ru", "meta": ["list"]},
        {"type": "video", "language": "ru", "meta": 5},
        {"type": "video", "language": "ru", "meta": None},
        {"type": "video", "language": "ru", "bad": {1, 2}},
    ],
)
def test_invalid_payload_is_failed_and_keeps_old_sidecar(
    tmp_path: Path,
    payload: object,
) -> None:
    context = _context(tmp_path)
    media = _media(context)
    old = media.with_suffix(".json")
    old.write_text('{"old": true}', encoding="utf-8")

    outcome = _run(context, {"media": media, "payload": payload})

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason
    assert old.read_text(encoding="utf-8") == '{"old": true}'
    assert not [path for path in context.work_dir.iterdir() if path.name.endswith(".tmp")]


@pytest.mark.parametrize(
    ("inputs", "expected_fragment"),
    [
        ({"media": "missing.mp4", "payload": {"type": "video", "language": "ru"}}, "не найден"),
        ({"media": "../outside.mp4", "payload": {"type": "video", "language": "ru"}}, "выходит"),
        ({"payload": {"type": "video", "language": "ru"}}, "путь"),
    ],
)
def test_bad_media_paths_are_failed(
    tmp_path: Path,
    inputs: dict[str, Any],
    expected_fragment: str,
) -> None:
    context = _context(tmp_path)
    outcome = _run(context, inputs)
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert expected_fragment in str(outcome.reason)


def test_media_without_suffix_is_failed(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media = context.work_dir / "clip"
    media.write_bytes(b"media")

    outcome = _run(context, {"media": media, "payload": {"type": "video", "language": "ru"}})

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "расширения" in str(outcome.reason)


def test_media_with_json_suffix_is_failed_and_preserved(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media = context.work_dir / "document.json"
    media.write_text('{"original": true}', encoding="utf-8")

    outcome = _run(context, {"media": media, "payload": {"type": "video", "language": "ru"}})

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "json" in str(outcome.reason).lower()
    assert media.read_text(encoding="utf-8") == '{"original": true}'


def test_media_symlink_escape_is_failed(tmp_path: Path) -> None:
    context = _context(tmp_path)
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"outside")
    link = context.work_dir / "link.mp4"
    link.symlink_to(outside)

    outcome = _run(context, {"media": link, "payload": {"type": "video", "language": "ru"}})
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert not outside.with_suffix(".json").exists()


@pytest.mark.parametrize(
    "config",
    [
        {"fields": []},
        {"fields": {"": "x"}},
        {"fields": {"x": float("inf")}},
        {"unknown": 1},
    ],
)
def test_invalid_sidecar_config_is_permanent(tmp_path: Path, config: dict[str, Any]) -> None:
    context = _context(tmp_path)
    with pytest.raises(CubePermanentError):
        SidecarCube().run([], config, context=context)


def test_atomic_replace_failure_cleans_temp_and_keeps_old_sidecar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _context(tmp_path)
    media = _media(context)
    sidecar = media.with_suffix(".json")
    sidecar.write_text('{"old": true}', encoding="utf-8")

    def fail_replace(_source: object, _destination: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(_local.os, "replace", fail_replace)
    outcome = _run(context, {"media": media, "payload": {"type": "video", "language": "ru"}})

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "записать sidecar" in str(outcome.reason)
    assert sidecar.read_text(encoding="utf-8") == '{"old": true}'
    leftovers = [path.name for path in context.work_dir.iterdir() if path.name != media.name]
    assert leftovers == ["clip.json"]


def test_duplicate_item_keys_are_permanent(tmp_path: Path) -> None:
    context = _context(tmp_path)
    media = _media(context)
    items = [
        CubeItem(
            key="dup", inputs={"media": media, "payload": {"type": "video", "language": "ru"}}
        ),
        CubeItem(
            key="dup", inputs={"media": media, "payload": {"type": "video", "language": "ru"}}
        ),
    ]
    with pytest.raises(CubePermanentError):
        SidecarCube().run(items, {}, context=context)
