"""Local check cube: image/video rules and outcome mapping."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcomeStatus,
)
from content_factory.services.cubes import CheckCube
from content_factory.services.cubes import check as check_module
from content_factory.services.cubes._local import (
    MediaReadError,
    ToolUnavailableError,
    VideoFacts,
)


def _context(tmp_path: Path) -> CubeContext:
    work = tmp_path / "work"
    data = tmp_path / "data"
    work.mkdir()
    data.mkdir()
    return CubeContext(data_dir=data, work_dir=work)


def _item(media: object, key: str = "a") -> list[CubeItem]:
    return [CubeItem(key=key, inputs={"media": media})]


def _image(path: Path, *, size: tuple[int, int] = (40, 30), fmt: str = "PNG") -> Path:
    image = Image.new("RGBA" if fmt == "PNG" else "RGB", size, (255, 0, 0, 128))
    image.save(path, format=fmt)
    return path


def _facts(**overrides: Any) -> VideoFacts:
    values: dict[str, Any] = {
        "duration": 5.0,
        "width": 320,
        "height": 240,
        "has_video": True,
        "has_audio": True,
        "fps": 24.0,
    }
    values.update(overrides)
    return VideoFacts(**values)


def _video(tmp_path: Path, data: bytes = b"v" * 50) -> Path:
    path = tmp_path / "work" / "clip.mp4"
    path.write_bytes(data)
    return path


def test_image_png_with_alpha_is_checked_and_returns_facts(tmp_path: Path) -> None:
    context = _context(tmp_path)
    path = _image(context.work_dir / "pic.png", size=(40, 30))

    result = CheckCube().run(_item(path), {"kind": "image", "image": {}}, context=context)

    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs == {
        "media": str(path.resolve()),
        "kind": "image",
        "width": 40,
        "height": 30,
        "bytes": path.stat().st_size,
    }


def test_image_jpeg_format_filter_and_size_rules(tmp_path: Path) -> None:
    context = _context(tmp_path)
    path = _image(context.work_dir / "pic.jpg", size=(40, 30), fmt="JPEG")
    config = {
        "kind": "image",
        "image": {
            "formats": ["jpeg"],
            "width": 40,
            "height": 30,
            "min_bytes": 1,
        },
    }
    cube = CheckCube()

    assert cube.run(_item(path), config, context=context).outcomes[0].status is CubeOutcomeStatus.OK

    png = _image(context.work_dir / "pic.png")
    rejected = cube.run(
        _item(png), {**config, "image": {**config["image"], "formats": ["jpeg"]}}, context=context
    )
    assert rejected.outcomes[0].status is CubeOutcomeStatus.REJECTED
    assert rejected.outcomes[0].reason

    wrong = cube.run(
        _item(path), {**config, "image": {**config["image"], "width": 41}}, context=context
    )
    assert wrong.outcomes[0].status is CubeOutcomeStatus.REJECTED
    assert "ширина" in str(wrong.outcomes[0].reason)

    small = cube.run(
        _item(path), {**config, "image": {**config["image"], "min_bytes": 10**9}}, context=context
    )
    assert small.outcomes[0].status is CubeOutcomeStatus.REJECTED


def test_image_broken_empty_foreign_and_bomb_are_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _context(tmp_path)
    cube = CheckCube()
    config = {"kind": "image", "image": {}}

    broken = context.work_dir / "broken.png"
    broken.write_bytes(b"not an image")
    outcome = cube.run(_item(broken), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert outcome.reason

    empty = context.work_dir / "empty.png"
    empty.write_bytes(b"")
    outcome = cube.run(_item(empty), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.REJECTED

    gif = context.work_dir / "pic.gif"
    Image.new("RGB", (10, 10), (1, 2, 3)).save(gif, format="GIF")
    outcome = cube.run(_item(gif), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "формат" in str(outcome.reason)

    bomb = _image(context.work_dir / "bomb.png", size=(100, 100))
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    outcome = cube.run(_item(bomb), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "большое" in str(outcome.reason)


def test_check_missing_or_escaped_path_is_failed(tmp_path: Path) -> None:
    context = _context(tmp_path)
    cube = CheckCube()
    config = {"kind": "image", "image": {}}

    missing = context.work_dir / "missing.png"
    outcome = cube.run(_item(missing), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason

    outside = tmp_path / "outside.png"
    _image(outside)
    outcome = cube.run(_item(outside), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.FAILED

    link = context.work_dir / "link.png"
    link.symlink_to(outside)
    outcome = cube.run(_item(link), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.FAILED

    outcome = cube.run(_item("../outside.png"), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.FAILED


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"kind": "audio", "image": {}},
        {"kind": "image"},
        {"kind": "video", "image": {}},
        {"kind": "image", "image": {}, "video": {}},
        {"kind": "image", "image": {}, "extra": 1},
        {"kind": "image", "image": {"formats": []}},
        {"kind": "image", "image": {"formats": ["gif"]}},
        {"kind": "image", "image": {"width": True}},
        {"kind": "image", "image": {"height": 0}},
        {"kind": "image", "image": {"unknown": 1}},
        {"kind": "video", "video": {"audio": "maybe"}},
        {"kind": "video", "video": {"fps": 0}},
        {"kind": "video", "video": {"fps": True}},
        {"kind": "video", "video": {"duration_tolerance": 1.0}},
        {"kind": "video", "video": {"duration_seconds": -1}},
        {"kind": "video", "video": {"min_bytes": -1}},
        {"kind": "video", "video": []},
    ],
)
def test_invalid_check_config_is_permanent(tmp_path: Path, config: dict[str, Any]) -> None:
    context = _context(tmp_path)
    with pytest.raises(CubePermanentError):
        CheckCube().run([], config, context=context)


def test_video_valid_reports_duration_and_checks_rules(tmp_path: Path) -> None:
    context = _context(tmp_path)
    path = _video(tmp_path)
    cube = CheckCube(probe=lambda _path, timeout=None: _facts())

    outcome = cube.run(
        _item(path),
        {"kind": "video", "video": {"min_bytes": 10, "width": 320, "height": 240}},
        context=context,
    ).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["duration"] == 5.0
    assert outcome.outputs["bytes"] == path.stat().st_size
    assert outcome.outputs["kind"] == "video"

    no_video = cube.run(
        _item(path),
        {"kind": "video", "video": {"min_bytes": 0}},
        context=context,
    )
    assert no_video.outcomes[0].status is CubeOutcomeStatus.OK

    default_min = CheckCube(probe=lambda _path, timeout=None: _facts()).run(
        _item(path), {"kind": "video", "video": {}}, context=context
    )
    assert default_min.outcomes[0].status is CubeOutcomeStatus.REJECTED
    assert "min_bytes" in str(default_min.outcomes[0].reason)

    big = _video(tmp_path, b"v" * 10240)
    assert (
        CheckCube(probe=lambda _path, timeout=None: _facts())
        .run(_item(big), {"kind": "video", "video": {}}, context=context)
        .outcomes[0]
        .status
        is CubeOutcomeStatus.OK
    )


def test_video_duration_boundary_and_audio_modes(tmp_path: Path) -> None:
    context = _context(tmp_path)
    path = _video(tmp_path)
    base = {"kind": "video", "video": {"min_bytes": 0, "duration_seconds": 2.0}}

    boundary = CheckCube(probe=lambda _path, timeout=None: _facts(duration=2.75))
    assert (
        boundary.run(_item(path), base, context=context).outcomes[0].status is CubeOutcomeStatus.OK
    )

    over = CheckCube(probe=lambda _path, timeout=None: _facts(duration=2.7501))
    assert (
        over.run(_item(path), base, context=context).outcomes[0].status
        is CubeOutcomeStatus.REJECTED
    )

    custom = CheckCube(probe=lambda _path, timeout=None: _facts(duration=2.75))
    config = {"kind": "video", "video": {**base["video"], "duration_tolerance": 0.1}}
    assert custom.run(_item(path), config, context=context).outcomes[0].status is (
        CubeOutcomeStatus.REJECTED
    )

    silent = CheckCube(probe=lambda _path, timeout=None: _facts(duration=2.0, has_audio=False))
    required = {
        "kind": "video",
        "video": {**base["video"], "audio": "required"},
    }
    assert silent.run(_item(path), required, context=context).outcomes[0].status is (
        CubeOutcomeStatus.REJECTED
    )
    forbidden = {
        "kind": "video",
        "video": {**base["video"], "audio": "forbidden"},
    }
    assert silent.run(_item(path), forbidden, context=context).outcomes[0].status is (
        CubeOutcomeStatus.OK
    )
    assert silent.run(_item(path), base, context=context).outcomes[0].status is CubeOutcomeStatus.OK
    loud = CheckCube(probe=lambda _path, timeout=None: _facts(duration=2.0, has_audio=True))
    assert loud.run(_item(path), forbidden, context=context).outcomes[0].status is (
        CubeOutcomeStatus.REJECTED
    )


def test_video_fps_must_match_configured_value(tmp_path: Path) -> None:
    context = _context(tmp_path)
    path = _video(tmp_path)
    config = {"kind": "video", "video": {"min_bytes": 0, "fps": 24}}

    good = CheckCube(probe=lambda _path, timeout=None: _facts(fps=24.0))
    outcome = good.run(_item(path), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["fps"] == 24.0

    wrong = CheckCube(probe=lambda _path, timeout=None: _facts(fps=25.0))
    outcome = wrong.run(_item(path), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "fps" in str(outcome.reason)

    fractional = CheckCube(probe=lambda _path, timeout=None: _facts(fps=23.976))
    outcome = fractional.run(_item(path), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "fps" in str(outcome.reason)

    unknown = CheckCube(probe=lambda _path, timeout=None: _facts(fps=None))
    outcome = unknown.run(_item(path), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "fps" in str(outcome.reason)


def test_video_explicit_duration_bounds_are_inclusive_and_strict(tmp_path: Path) -> None:
    context = _context(tmp_path)
    path = _video(tmp_path)
    config = {
        "kind": "video",
        "video": {
            "width": 1080,
            "height": 1920,
            "fps": 24,
            "min_bytes": 0,
            "duration_seconds": 5.0,
            "duration_tolerance": 0.5,
            "audio": "forbidden",
        },
    }

    def cube_for(duration: float, *, has_audio: bool = False) -> CheckCube:
        return CheckCube(
            probe=lambda _path, timeout=None: _facts(
                duration=duration,
                width=1080,
                height=1920,
                has_audio=has_audio,
                fps=24.0,
            )
        )

    for duration in (4.5, 5.5):
        outcome = cube_for(duration).run(_item(path), config, context=context).outcomes[0]
        assert outcome.status is CubeOutcomeStatus.OK, duration

    for duration in (4.49, 5.51):
        outcome = cube_for(duration).run(_item(path), config, context=context).outcomes[0]
        assert outcome.status is CubeOutcomeStatus.REJECTED, duration
        assert "длительность" in str(outcome.reason)

    loud = cube_for(5.0, has_audio=True).run(_item(path), config, context=context).outcomes[0]
    assert loud.status is CubeOutcomeStatus.REJECTED
    assert "аудиодорожка" in str(loud.reason)


def test_video_geometry_and_stream_rule_rejections(tmp_path: Path) -> None:
    context = _context(tmp_path)
    path = _video(tmp_path)
    cube = CheckCube(probe=lambda _path, timeout=None: _facts())
    config = {"kind": "video", "video": {"min_bytes": 0, "width": 100}}
    outcome = cube.run(_item(path), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "ширина" in str(outcome.reason)

    height = {"kind": "video", "video": {"min_bytes": 0, "height": 100}}
    assert cube.run(_item(path), height, context=context).outcomes[0].status is (
        CubeOutcomeStatus.REJECTED
    )
    no_stream = CheckCube(probe=lambda _path, timeout=None: _facts(has_video=False))
    outcome = no_stream.run(
        _item(path), {"kind": "video", "video": {"min_bytes": 0}}, context=context
    ).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.REJECTED
    assert "видеопоток" in str(outcome.reason)


def test_video_tool_failures_are_retry_and_bad_media_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _context(tmp_path)
    path = _video(tmp_path)
    config = {"kind": "video", "video": {"min_bytes": 0}}

    def unavailable(_path: Path, timeout: float | None = None) -> VideoFacts:
        raise ToolUnavailableError("нет ffprobe")

    outcome = CheckCube(probe=unavailable).run(_item(path), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert outcome.reason

    def timeout(_path: Path, timeout: float | None = None) -> VideoFacts:
        raise subprocess.TimeoutExpired("ffprobe", 1)

    outcome = CheckCube(probe=timeout).run(_item(path), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.RETRY

    def broken(_path: Path, timeout: float | None = None) -> VideoFacts:
        raise MediaReadError("битый файл")

    outcome = CheckCube(probe=broken).run(_item(path), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.REJECTED

    def crash(_path: Path, timeout: float | None = None) -> VideoFacts:
        raise OSError("ffprobe missing")

    outcome = CheckCube(probe=crash).run(_item(path), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.RETRY

    monkeypatch.setattr(
        check_module,
        "_probe_media",
        lambda _path, timeout: (_ for _ in ()).throw(ToolUnavailableError("none")),
    )
    outcome = CheckCube().run(_item(path), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.RETRY


def test_probe_video_restricts_protocols_and_demuxers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from content_factory.services.cubes import _local

    path = tmp_path / "clip.mp4"
    path.write_bytes(b"video")
    seen: dict[str, Any] = {}

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen["command"] = list(command)
        payload = {
            "format": {"duration": "2.5"},
            "streams": [
                {
                    "codec_type": "video",
                    "width": 320,
                    "height": 240,
                    "r_frame_rate": "24/1",
                    "avg_frame_rate": "24/1",
                }
            ],
        }
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(_local.subprocess, "run", fake_run)
    facts = _local.probe_video(path, timeout=1.0)

    assert facts.width == 320
    assert facts.fps == 24.0
    command = seen["command"]
    protocol_index = command.index("-protocol_whitelist")
    assert command[protocol_index + 1] == "file"
    assert "-format_whitelist" in command


def test_video_path_errors_and_relative_media(tmp_path: Path) -> None:
    context = _context(tmp_path)
    path = _video(tmp_path)
    cube = CheckCube(probe=lambda _path, timeout=None: _facts(duration=5.0))
    config = {"kind": "video", "video": {"min_bytes": 0}}

    relative = cube.run(_item("clip.mp4"), config, context=context).outcomes[0]
    assert relative.status is CubeOutcomeStatus.OK
    assert relative.outputs["media"] == str(path.resolve())

    missing = cube.run(_item("missing.mp4"), config, context=context).outcomes[0]
    assert missing.status is CubeOutcomeStatus.FAILED

    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"video")
    escaped = cube.run(_item(outside), config, context=context).outcomes[0]
    assert escaped.status is CubeOutcomeStatus.FAILED
