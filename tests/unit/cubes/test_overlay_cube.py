"""Local overlay cube: data styles, image/video output, audio and retries."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageFont

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcomeStatus,
)
from content_factory.services.cubes import OverlayCube
from content_factory.services.cubes import overlay as overlay_module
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
    (work / "fonts").mkdir()
    (work / "fonts" / "ui.ttf").write_bytes(b"fake font")
    return CubeContext(data_dir=data, work_dir=work)


def _font_loader(_source: str | Path, size: float) -> Any:
    return ImageFont.load_default(size=max(1, int(round(size))))


def _style(**overrides: Any) -> dict[str, Any]:
    style: dict[str, Any] = {
        "font": "fonts/ui.ttf",
        "colors": {"accent": "#ff0000", "panel": [0, 0, 0, 128]},
        "blocks": [
            {
                "x": 10,
                "y": 15,
                "width": 90,
                "height": 70,
                "size": 20,
                "color": "accent",
                "background": "panel",
                "align": "center",
                "template": "{title}",
            }
        ],
        "decorations": [
            {"type": "rect", "x": 0, "y": 0, "width": 20, "height": 20, "color": "#00ff00"},
            {"type": "ellipse", "x": 2, "y": 2, "width": 10, "height": 10, "color": "accent"},
            {
                "type": "line",
                "x1": 0,
                "y1": 0,
                "x2": 30,
                "y2": 30,
                "color": "#0000ff",
                "stroke": 2,
            },
            {
                "type": "text",
                "x": 0,
                "y": 85,
                "width": 110,
                "height": 15,
                "size": 12,
                "color": "#ffffff",
                "align": "right",
                "template": "{title} {n}",
            },
        ],
    }
    style.update(overrides)
    return style


def _image(path: Path, fmt: str = "PNG") -> Path:
    mode = "RGBA" if fmt == "PNG" else "RGB"
    Image.new(mode, (120, 100), (10, 20, 30, 255)).save(path, format=fmt)
    return path


def _item(media: object, **inputs: Any) -> list[CubeItem]:
    return [CubeItem(key="a", inputs={"media": media, "title": "Кириллица", "n": 3, **inputs})]


def _facts(**overrides: Any) -> VideoFacts:
    values: dict[str, Any] = {
        "duration": 5.0,
        "width": 120,
        "height": 100,
        "has_video": True,
        "has_audio": True,
    }
    values.update(overrides)
    return VideoFacts(**values)


class _FakeFfmpeg:
    """Fake ffmpeg port that records the command and writes output bytes."""

    def __init__(self, *, fail: bool = False, raise_error: Exception | None = None) -> None:
        self.commands: list[list[str]] = []
        self._fail = fail
        self._raise = raise_error

    def __call__(self, command: list[str]) -> object:
        self.commands.append(list(command))
        if self._raise is not None:
            raise self._raise
        if self._fail:
            return subprocess.CompletedProcess(command, 1, "", "boom")
        Path(command[-1]).write_bytes(b"rendered video")
        return subprocess.CompletedProcess(command, 0, "", "")


def _video(tmp_path: Path) -> Path:
    path = tmp_path / "work" / "clip.mp4"
    path.write_bytes(b"video")
    return path


def test_image_png_and_jpeg_overlay_with_data_style(tmp_path: Path) -> None:
    context = _context(tmp_path)
    cube = OverlayCube(font_loader=_font_loader)
    source = _image(context.work_dir / "input.png")

    result = cube.run(
        _item(source, texts={"title": "Заголовок"}),
        {"output": "out/result.png", "style": _style()},
        context=context,
    )

    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["kind"] == "image"
    output = context.work_dir / "out" / "result.png"
    assert outcome.outputs["media"] == str(output.resolve())
    with Image.open(output) as rendered:
        assert rendered.format == "PNG"
        assert rendered.size == (120, 100)
        assert rendered.convert("RGBA").getpixel((5, 5)) != (10, 20, 30, 255)

    jpg_source = _image(context.work_dir / "input.jpg", fmt="JPEG")
    outcome = cube.run(
        _item(jpg_source),
        {"output": "out/result.jpg", "style": _style()},
        context=context,
    ).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    with Image.open(context.work_dir / "out" / "result.jpg") as rendered:
        assert rendered.format == "JPEG"
        assert rendered.mode == "RGB"


def test_image_style_values_and_font_errors_are_failed(tmp_path: Path) -> None:
    context = _context(tmp_path)
    cube = OverlayCube(font_loader=_font_loader)
    source = _image(context.work_dir / "input.png")
    config = {"output": "out.png", "style": _style()}

    empty = cube.run(_item(source, texts={"title": "   "}), config, context=context).outcomes[0]
    assert empty.status is CubeOutcomeStatus.FAILED
    assert empty.reason

    missing_value = cube.run(
        [CubeItem(key="a", inputs={"media": source})], config, context=context
    ).outcomes[0]
    assert missing_value.status is CubeOutcomeStatus.FAILED

    bad_color = _style(blocks=[{**_style()["blocks"][0], "color": "not-a-color"}])
    outcome = cube.run(_item(source), {"output": "out.png", "style": bad_color}, context=context)
    assert outcome.outcomes[0].status is CubeOutcomeStatus.FAILED

    bad_font = _style(font="fonts/missing.ttf")
    outcome = cube.run(_item(source), {"output": "out.png", "style": bad_font}, context=context)
    assert outcome.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert not (context.work_dir / "out.png").exists()

    outside_font = context.work_dir.parent / "outside.ttf"
    outside_font.write_bytes(b"font")
    outcome = cube.run(
        _item(source),
        {"output": "out.png", "style": _style(font=str(outside_font))},
        context=context,
    )
    assert outcome.outcomes[0].status is CubeOutcomeStatus.FAILED


def test_image_missing_media_and_audio_input_are_failed(tmp_path: Path) -> None:
    context = _context(tmp_path)
    cube = OverlayCube(font_loader=_font_loader)
    config = {"output": "out.png", "style": _style()}

    missing = cube.run(_item("missing.png"), config, context=context).outcomes[0]
    assert missing.status is CubeOutcomeStatus.FAILED
    assert missing.reason

    source = _image(context.work_dir / "input.png")
    audio = context.work_dir / "audio.m4a"
    audio.write_bytes(b"audio")
    audio_config = {
        "output": "out.png",
        "style": _style(),
        "audio_input": "audio",
    }
    outcome = cube.run(_item(source, audio=audio), audio_config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "аудио" in str(outcome.reason)


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"output": "/tmp/out.png", "style": _style()},
        {"output": "../out.png", "style": _style()},
        {"output": "a\\b.png", "style": _style()},
        {"output": "out.txt", "style": _style()},
        {"output": "out.webm", "style": _style()},
        {"output": "out.mkv", "style": _style()},
        {"output": "out.mov", "style": _style()},
        {"output": "out.png", "style": []},
        {"output": "out.png", "style": _style(), "audio_input": ""},
        {"output": "out.png", "style": _style(), "extra": 1},
    ],
)
def test_invalid_overlay_config_is_permanent(tmp_path: Path, config: dict[str, Any]) -> None:
    context = _context(tmp_path)
    with pytest.raises(CubePermanentError):
        OverlayCube(font_loader=_font_loader).run([], config, context=context)


def test_video_without_external_audio_keeps_source_audio(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _video(tmp_path)
    ffmpeg = _FakeFfmpeg()
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(has_audio=True),
        ffmpeg=ffmpeg,
        font_loader=_font_loader,
    )

    outcome = cube.run(
        _item(source, texts={"title": "Видео"}),
        {"output": "out/result.mp4", "style": _style()},
        context=context,
    ).outcomes[0]

    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs == {
        "media": str((context.work_dir / "out" / "result.mp4").resolve()),
        "kind": "video",
        "has_audio": True,
    }
    output = context.work_dir / "out" / "result.mp4"
    assert output.read_bytes() == b"rendered video"
    assert output.stat().st_mode & 0o777 == 0o644
    command = ffmpeg.commands[0]
    assert "-map" in command and "0:a?" in command
    assert "-an" not in command
    assert command[-1].endswith(".mp4")
    protocol_index = command.index("-protocol_whitelist")
    assert command[protocol_index + 1] == "file"
    assert "-format_whitelist" in command


def test_video_silent_and_external_audio_replace_policy(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _video(tmp_path)
    silent_ffmpeg = _FakeFfmpeg()
    silent = OverlayCube(
        probe=lambda _path, timeout=None: _facts(has_audio=False),
        ffmpeg=silent_ffmpeg,
        font_loader=_font_loader,
    )
    outcome = silent.run(
        _item(source),
        {"output": "silent.mp4", "style": _style()},
        context=context,
    ).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["has_audio"] is False
    assert "-an" in silent_ffmpeg.commands[0]

    audio = context.work_dir / "music.m4a"
    audio.write_bytes(b"audio")
    external_ffmpeg = _FakeFfmpeg()
    external = OverlayCube(
        probe=lambda _path, timeout=None: _facts(has_audio=True),
        ffmpeg=external_ffmpeg,
        font_loader=_font_loader,
    )
    config = {
        "output": "external.mp4",
        "style": _style(),
        "audio_input": "audio",
    }
    outcome = external.run(_item(source, audio=audio), config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["has_audio"] is True
    command = external_ffmpeg.commands[0]
    assert str(audio.resolve()) in command
    assert "-stream_loop" in command and "-shortest" in command
    assert "2:a" in command


def test_video_missing_external_audio_and_probe_failures(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _video(tmp_path)
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(),
        ffmpeg=_FakeFfmpeg(),
        font_loader=_font_loader,
    )
    config = {
        "output": "out.mp4",
        "style": _style(),
        "audio_input": "audio",
    }
    missing_audio = cube.run(_item(source, audio="no-audio.m4a"), config, context=context)
    assert missing_audio.outcomes[0].status is CubeOutcomeStatus.FAILED

    def unavailable(_path: Path, timeout: float | None = None) -> VideoFacts:
        raise ToolUnavailableError("нет ffprobe")

    outcome = (
        OverlayCube(
            probe=unavailable,
            ffmpeg=_FakeFfmpeg(),
            font_loader=_font_loader,
        )
        .run(
            _item(source),
            {"output": "out.mp4", "style": _style()},
            context=context,
        )
        .outcomes[0]
    )
    assert outcome.status is CubeOutcomeStatus.RETRY

    def broken(_path: Path, timeout: float | None = None) -> VideoFacts:
        raise MediaReadError("битый файл")

    outcome = (
        OverlayCube(
            probe=broken,
            ffmpeg=_FakeFfmpeg(),
            font_loader=_font_loader,
        )
        .run(
            _item(source),
            {"output": "out.mp4", "style": _style()},
            context=context,
        )
        .outcomes[0]
    )
    assert outcome.status is CubeOutcomeStatus.FAILED

    no_stream = (
        OverlayCube(
            probe=lambda _path, timeout=None: _facts(has_video=False),
            ffmpeg=_FakeFfmpeg(),
            font_loader=_font_loader,
        )
        .run(
            _item(source),
            {"output": "out.mp4", "style": _style()},
            context=context,
        )
        .outcomes[0]
    )
    assert no_stream.status is CubeOutcomeStatus.FAILED


@pytest.mark.parametrize(
    "ffmpeg",
    [
        _FakeFfmpeg(fail=True),
        _FakeFfmpeg(raise_error=OSError("ffmpeg missing")),
        _FakeFfmpeg(raise_error=subprocess.TimeoutExpired("ffmpeg", 1)),
    ],
)
def test_ffmpeg_failures_are_retry_and_keep_output_intact(
    tmp_path: Path,
    ffmpeg: _FakeFfmpeg,
) -> None:
    context = _context(tmp_path)
    source = _video(tmp_path)
    output = context.work_dir / "out.mp4"
    output.write_bytes(b"old output")
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(),
        ffmpeg=ffmpeg,
        font_loader=_font_loader,
    )

    outcome = cube.run(
        _item(source),
        {"output": "out.mp4", "style": _style()},
        context=context,
    ).outcomes[0]

    assert outcome.status is CubeOutcomeStatus.RETRY
    assert outcome.reason
    assert output.read_bytes() == b"old output"
    leftovers = sorted(path.name for path in context.work_dir.iterdir() if path.name != "out.mp4")
    assert not [name for name in leftovers if name.startswith(".out.")]


def test_image_write_failure_keeps_old_output(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _image(context.work_dir / "input.png")
    output = context.work_dir / "out.png"
    output.write_bytes(b"old image")
    cube = OverlayCube(
        font_loader=lambda _source, _size: (_ for _ in ()).throw(OSError("font fail")),
    )

    outcome = cube.run(
        _item(source),
        {"output": "out.png", "style": _style()},
        context=context,
    ).outcomes[0]

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert output.read_bytes() == b"old image"
    assert not [
        path.name for path in context.work_dir.iterdir() if path.name.startswith(".out.png.")
    ]


def test_video_output_type_mismatch_is_failed(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _video(tmp_path)
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(),
        ffmpeg=_FakeFfmpeg(),
        font_loader=_font_loader,
    )
    outcome = cube.run(
        _item(source),
        {"output": "out.png", "style": _style()},
        context=context,
    ).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason


def test_image_decompression_bomb_warning_is_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _context(tmp_path)
    source = _image(context.work_dir / "input.png")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 7000)
    cube = OverlayCube(font_loader=_font_loader)

    outcome = cube.run(
        _item(source),
        {"output": "out.png", "style": _style()},
        context=context,
    ).outcomes[0]

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "большое" in str(outcome.reason)
    assert not (context.work_dir / "out.png").exists()


def test_video_huge_frame_is_failed_before_render(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _video(tmp_path)
    ffmpeg = _FakeFfmpeg()
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(width=100000, height=100000),
        ffmpeg=ffmpeg,
        font_loader=_font_loader,
    )

    outcome = cube.run(
        _item(source),
        {"output": "out.mp4", "style": _style()},
        context=context,
    ).outcomes[0]

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert "разрешение" in str(outcome.reason)
    assert ffmpeg.commands == []
    assert not (context.work_dir / "out.mp4").exists()


def test_video_output_directory_failure_is_failed(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _video(tmp_path)
    blocker = context.work_dir / "blocker"
    blocker.write_bytes(b"file")
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(),
        ffmpeg=_FakeFfmpeg(),
        font_loader=_font_loader,
    )

    outcome = cube.run(
        _item(source),
        {"output": "blocker/out.mp4", "style": _style()},
        context=context,
    ).outcomes[0]

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert blocker.read_bytes() == b"file"
    assert not [path.name for path in context.work_dir.iterdir() if path.name.startswith(".out.")]


def test_second_temp_file_failure_cleans_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _context(tmp_path)
    source = _video(tmp_path)
    original = overlay_module.tempfile.mkstemp
    calls = 0

    def failing_mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("no space left")
        return original(*args, **kwargs)

    monkeypatch.setattr(overlay_module.tempfile, "mkstemp", failing_mkstemp)
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(),
        ffmpeg=_FakeFfmpeg(),
        font_loader=_font_loader,
    )

    outcome = cube.run(
        _item(source),
        {"output": "out.mp4", "style": _style()},
        context=context,
    ).outcomes[0]

    assert outcome.status is CubeOutcomeStatus.FAILED
    assert not [path.name for path in context.work_dir.iterdir() if path.name.startswith(".out.")]
