"""Local overlay cube: data styles, image/video output, audio and retries."""

from __future__ import annotations

import re
import subprocess
import wave
from pathlib import Path
from typing import Any

import imageio_ffmpeg
import pytest
from PIL import Image, ImageFont

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcomeStatus,
)
from content_factory.schemas.cubes.overlay import LegacyCardStyle, OverlayBackground
from content_factory.services.cubes import OverlayCube
from content_factory.services.cubes import overlay as overlay_module
from content_factory.services.cubes._local import (
    MediaReadError,
    ToolUnavailableError,
    VideoFacts,
)
from content_factory.services.cubes._overlay_render import (
    StyleError,
    parse_legacy_card,
    parse_style,
    render_layer,
    render_legacy_card,
    resolve_color,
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


def _audio_filter(command: list[str]) -> str:
    """Return the audio filter expression of one ffmpeg command."""
    return command[command.index("-af") + 1]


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
    assert missing.status is CubeOutcomeStatus.RETRY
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
        {"output": "out.mp4", "style": _style(), "format": []},
        {"output": "out.mp4", "style": _style(), "audio": []},
        {"output": "out.mp4", "style": _style(), "format": {"width": 0}},
        {"output": "out.mp4", "style": _style(), "format": {"height": -5}},
        {"output": "out.mp4", "style": _style(), "format": {"crop": "fit"}},
        {"output": "out.mp4", "style": _style(), "format": {"crop": []}},
        {"output": "out.mp4", "style": _style(), "audio": {"mode": []}},
        {"output": "out.mp4", "style": _style(), "format": {"fps": 0}},
        {"output": "out.mp4", "style": _style(), "format": {"start": -1}},
        {"output": "out.mp4", "style": _style(), "format": {"duration": 0}},
        {"output": "out.mp4", "style": _style(), "format": {"crf": 52}},
        {"output": "out.mp4", "style": _style(), "format": {"preset": "bad"}},
        {"output": "out.mp4", "style": _style(), "format": {"unknown": 1}},
        {"output": "out.mp4", "style": _style(), "audio": {"mode": "bad"}},
        {"output": "out.mp4", "style": _style(), "audio": {"mode": "silent", "codec": "mp3"}},
        {"output": "out.mp4", "style": _style(), "audio": {"mode": "silent", "bitrate": ""}},
        {"output": "out.mp4", "style": _style(), "audio": {"mode": "silent", "volume": -1}},
        {"output": "out.mp4", "style": _style(), "audio": {"mode": "silent", "loop": "yes"}},
        {"output": "out.mp4", "style": _style(), "audio": {"mode": "music"}},
        {"output": "out.png", "style": _style(), "audio": {"mode": "silent"}},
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
    assert "atrim=end=5,asetpts=PTS-STARTPTS" in _audio_filter(command)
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
    assert missing_audio.outcomes[0].status is CubeOutcomeStatus.RETRY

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
    assert outcome.status is CubeOutcomeStatus.RETRY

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


def test_audio_music_mode_command_defaults_and_custom_options(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _video(tmp_path)
    audio = context.work_dir / "music.mp3"
    audio.write_bytes(b"music")
    ffmpeg = _FakeFfmpeg()
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(has_audio=True),
        ffmpeg=ffmpeg,
        font_loader=_font_loader,
    )

    default = cube.run(
        _item(source, audio=audio),
        {
            "output": "out.mp4",
            "style": _style(),
            "audio_input": "audio",
            "audio": {"mode": "music"},
        },
        context=context,
    ).outcomes[0]
    assert default.status is CubeOutcomeStatus.OK
    assert default.outputs["has_audio"] is True
    assert len(ffmpeg.commands) == 1
    command = ffmpeg.commands[0]
    assert "-stream_loop" in command
    assert command[command.index("-stream_loop") + 1] == "-1"
    assert str(audio.resolve()) in command
    assert "volume=0.35,afade=t=in:st=0:d=0.5,atrim=end=5,asetpts=PTS-STARTPTS" in command
    assert "-t" not in command
    assert "-shortest" not in command
    assert command[command.index("-c:a") + 1] == "aac"
    assert command[command.index("-b:a") + 1] == "128k"
    assert command[command.index("-preset") + 1] == "fast"
    assert command[command.index("-crf") + 1] == "18"
    assert "+faststart" in command

    ffmpeg.commands.clear()
    custom = cube.run(
        _item(source, audio=audio),
        {
            "output": "out.mp4",
            "style": _style(),
            "audio_input": "audio",
            "audio": {
                "mode": "music",
                "volume": 0.25,
                "fade_in": 0.8,
                "loop": False,
                "bitrate": "192k",
            },
        },
        context=context,
    ).outcomes[0]
    assert custom.status is CubeOutcomeStatus.OK
    command = ffmpeg.commands[0]
    assert "-stream_loop" not in command
    assert "volume=0.25,afade=t=in:st=0:d=0.8,atrim=end=5,asetpts=PTS-STARTPTS" in command
    assert command[command.index("-b:a") + 1] == "192k"


class _RotationConnection:
    """Transaction port of the fake rotation store."""

    def __init__(self) -> None:
        self.begun = 0
        self.commits = 0
        self.rollbacks = 0

    def begin(self) -> None:
        self.begun += 1

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


class _RotationStore:
    """Fake rotation store that hands out positions of one circular cycle."""

    def __init__(self, *, fail: bool = False) -> None:
        self.claims: list[tuple[str, str, str]] = []
        self.cursor = 0
        self._fail = fail
        self.connection = _RotationConnection()

    def claim(
        self,
        *,
        profile_id: str,
        rotation_key: str,
        track_count: int,
        item_key: str,
        now: Any,
    ) -> int:
        if self._fail:
            raise RuntimeError("database is locked")
        self.claims.append((profile_id, rotation_key, item_key))
        index = self.cursor % track_count
        self.cursor += 1
        return index


class _RotationPort:
    """Durable state port carrying only the rotation adapter."""

    def __init__(self, store: _RotationStore) -> None:
        self._store = store

    @property
    def audio_rotation(self) -> _RotationStore:
        return self._store


def _rotation_context(tmp_path: Path, store: _RotationStore) -> CubeContext:
    context = _context(tmp_path)
    return context.model_copy(
        update={"owner_id": "dating/profile_1", "state": _RotationPort(store)}
    )


def _tracks(context: CubeContext, count: int = 9) -> list[Path]:
    tracks: list[Path] = []
    for index in range(count):
        track = context.work_dir / f"track_{index}.mp3"
        track.write_bytes(b"music")
        tracks.append(track)
    return tracks


def test_audio_tracks_rotate_in_order_and_repeat_only_after_the_cycle(tmp_path: Path) -> None:
    store = _RotationStore()
    context = _rotation_context(tmp_path, store)
    tracks = _tracks(context)
    source = _video(tmp_path)
    ffmpeg = _FakeFfmpeg()
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(has_audio=True),
        ffmpeg=ffmpeg,
        font_loader=_font_loader,
    )
    items = [
        CubeItem(key=f"item-{index}", inputs={"media": source, "title": "Текст", "n": 3})
        for index in range(10)
    ]
    config = {
        "output": "out.mp4",
        "style": _style(),
        "audio": {"mode": "music"},
        "audio_tracks": [str(track) for track in tracks],
    }

    result = cube.run(items, config, context=context)

    assert all(outcome.status is CubeOutcomeStatus.OK for outcome in result.outcomes)
    for index, command in enumerate(ffmpeg.commands[:9]):
        assert str(tracks[index].resolve()) in command
    assert str(tracks[0].resolve()) in ffmpeg.commands[9]
    assert [claim[0] for claim in store.claims] == ["dating/profile_1"] * 10
    assert [claim[1] for claim in store.claims] == ["music"] * 10
    assert [claim[2] for claim in store.claims] == [f"item-{index}" for index in range(10)]
    assert store.connection.commits == 10
    assert store.connection.rollbacks == 0


def test_audio_tracks_cut_the_selected_track_to_the_clip_length(tmp_path: Path) -> None:
    context = _rotation_context(tmp_path, _RotationStore())
    tracks = _tracks(context, count=2)
    source = _video(tmp_path)
    ffmpeg = _FakeFfmpeg()
    config = {
        "output": "out.mp4",
        "style": _style(),
        "audio": {"mode": "music"},
        "audio_tracks": [str(track) for track in tracks],
    }

    short = (
        OverlayCube(
            probe=lambda _path, timeout=None: _facts(duration=4.7, has_audio=True),
            ffmpeg=ffmpeg,
            font_loader=_font_loader,
        )
        .run(_item(source), config, context=context)
        .outcomes[0]
    )

    assert short.status is CubeOutcomeStatus.OK
    command = ffmpeg.commands[0]
    assert command[command.index("-stream_loop") + 1] == "-1"
    assert "atrim=end=4.7,asetpts=PTS-STARTPTS" in _audio_filter(command)
    assert "-t" not in command
    assert "-shortest" not in command

    ffmpeg.commands.clear()
    long = (
        OverlayCube(
            probe=lambda _path, timeout=None: _facts(duration=12.0, has_audio=True),
            ffmpeg=ffmpeg,
            font_loader=_font_loader,
        )
        .run(_item(source), config, context=context)
        .outcomes[0]
    )

    assert long.status is CubeOutcomeStatus.OK
    assert "atrim=end=6,asetpts=PTS-STARTPTS" in _audio_filter(ffmpeg.commands[0])


@pytest.mark.parametrize(
    ("format_spec", "filter_fragment"),
    [
        ({"start": 1.0}, "atrim=end=4,asetpts=PTS-STARTPTS"),
        ({"start": 1.0, "duration": 10.0}, "atrim=end=4,asetpts=PTS-STARTPTS"),
        ({"duration": 3.0}, "atrim=end=3,asetpts=PTS-STARTPTS"),
    ],
)
def test_music_length_follows_start_duration_and_remaining_source(
    tmp_path: Path,
    format_spec: dict[str, Any],
    filter_fragment: str,
) -> None:
    context = _rotation_context(tmp_path, _RotationStore())
    track = _tracks(context, count=1)[0]
    source = _video(tmp_path)
    ffmpeg = _FakeFfmpeg()
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(duration=5.0, has_audio=True),
        ffmpeg=ffmpeg,
        font_loader=_font_loader,
    )

    outcome = cube.run(
        _item(source),
        {
            "output": "out.mp4",
            "style": _style(),
            "audio": {"mode": "music"},
            "audio_tracks": [str(track)],
            "format": format_spec,
        },
        context=context,
    ).outcomes[0]

    assert outcome.status is CubeOutcomeStatus.OK
    assert filter_fragment in _audio_filter(ffmpeg.commands[0])


def test_audio_rotation_uses_the_format_duration_and_single_track_list(
    tmp_path: Path,
) -> None:
    context = _rotation_context(tmp_path, _RotationStore())
    track = _tracks(context, count=1)[0]
    source = _video(tmp_path)
    ffmpeg = _FakeFfmpeg()
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(duration=9.0, has_audio=True),
        ffmpeg=ffmpeg,
        font_loader=_font_loader,
    )
    outcome = cube.run(
        _item(source),
        {
            "output": "out.mp4",
            "style": _style(),
            "audio": {"mode": "music"},
            "audio_tracks": [str(track)],
            "format": {"duration": 5.5},
        },
        context=context,
    ).outcomes[0]

    assert outcome.status is CubeOutcomeStatus.OK
    assert str(track.resolve()) in ffmpeg.commands[0]
    assert "atrim=end=5.5,asetpts=PTS-STARTPTS" in _audio_filter(ffmpeg.commands[0])


def test_single_audio_track_works_without_rotation_state(tmp_path: Path) -> None:
    context = _context(tmp_path)
    track = _tracks(context, count=1)[0]
    source = _video(tmp_path)
    ffmpeg = _FakeFfmpeg()
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(has_audio=True),
        ffmpeg=ffmpeg,
        font_loader=_font_loader,
    )

    outcome = cube.run(
        _item(source),
        {
            "output": "out.mp4",
            "style": _style(),
            "audio": {"mode": "music"},
            "audio_tracks": [str(track)],
        },
        context=context,
    ).outcomes[0]

    assert outcome.status is CubeOutcomeStatus.OK
    assert str(track.resolve()) in ffmpeg.commands[0]


def test_audio_rotation_without_durable_state_is_permanent(tmp_path: Path) -> None:
    context = _context(tmp_path)
    tracks = _tracks(context, count=2)
    cube = OverlayCube(font_loader=_font_loader)

    with pytest.raises(CubePermanentError, match="ротации"):
        cube.run(
            _item(_video(tmp_path)),
            {
                "output": "out.mp4",
                "style": _style(),
                "audio": {"mode": "music"},
                "audio_tracks": [str(track) for track in tracks],
            },
            context=context,
        )


def test_missing_rotation_track_retries_only_its_item(tmp_path: Path) -> None:
    store = _RotationStore()
    context = _rotation_context(tmp_path, store)
    tracks = _tracks(context, count=2)
    tracks[1].unlink()
    source = _video(tmp_path)
    ffmpeg = _FakeFfmpeg()
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(has_audio=True),
        ffmpeg=ffmpeg,
        font_loader=_font_loader,
    )
    items = [
        CubeItem(key="first", inputs={"media": source, "title": "Текст", "n": 3}),
        CubeItem(key="second", inputs={"media": source, "title": "Текст", "n": 3}),
    ]

    result = cube.run(
        items,
        {
            "output": "out.mp4",
            "style": _style(),
            "audio": {"mode": "music"},
            "audio_tracks": [str(track) for track in tracks],
        },
        context=context,
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert result.outcomes[1].status is CubeOutcomeStatus.RETRY
    assert "не найдена" in (result.outcomes[1].reason or "")
    assert len(ffmpeg.commands) == 1


def test_audio_rotation_database_error_retries_the_item(tmp_path: Path) -> None:
    context = _rotation_context(tmp_path, _RotationStore(fail=True))
    tracks = _tracks(context, count=2)
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(has_audio=True),
        ffmpeg=_FakeFfmpeg(),
        font_loader=_font_loader,
    )

    outcome = cube.run(
        _item(_video(tmp_path)),
        {
            "output": "out.mp4",
            "style": _style(),
            "audio": {"mode": "music"},
            "audio_tracks": [str(track) for track in tracks],
        },
        context=context,
    ).outcomes[0]

    assert outcome.status is CubeOutcomeStatus.RETRY
    assert "ротации" in (outcome.reason or "")


@pytest.mark.parametrize(
    "config",
    [
        {
            "output": "out.mp4",
            "style": _style(),
            "audio": {"mode": "music"},
            "audio_tracks": [],
        },
        {
            "output": "out.mp4",
            "style": _style(),
            "audio": {"mode": "music"},
            "audio_input": "audio",
            "audio_tracks": ["track.mp3"],
        },
        {
            "output": "out.mp4",
            "style": _style(),
            "audio": {"mode": "silent"},
            "audio_tracks": ["track.mp3"],
        },
        {
            "output": "out.mp4",
            "style": _style(),
            "audio_tracks": [3],
        },
    ],
)
def test_audio_tracks_config_is_validated(tmp_path: Path, config: dict[str, Any]) -> None:
    cube = OverlayCube(font_loader=_font_loader)
    context = _context(tmp_path)
    source = _video(tmp_path)
    with pytest.raises(CubePermanentError, match="audio_tracks|audio_input"):
        cube.run(_item(source), config, context=context)


def test_audio_keep_and_silent_modes_including_video_without_audio(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _video(tmp_path)
    ffmpeg = _FakeFfmpeg()
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(has_audio=True),
        ffmpeg=ffmpeg,
        font_loader=_font_loader,
    )

    keep = cube.run(
        _item(source),
        {"output": "keep.mp4", "style": _style(), "audio": {"mode": "keep"}},
        context=context,
    ).outcomes[0]
    assert keep.status is CubeOutcomeStatus.OK
    assert keep.outputs["has_audio"] is True
    command = ffmpeg.commands[0]
    assert command[command.index("-map", command.index("[v]") + 1) + 1] == "0:a?"
    assert command[command.index("-c:a") + 1] == "aac"
    assert command[command.index("-b:a") + 1] == "128k"
    assert "-an" not in command

    ffmpeg.commands.clear()
    silent = cube.run(
        _item(source),
        {"output": "silent.mp4", "style": _style(), "audio": {"mode": "silent"}},
        context=context,
    ).outcomes[0]
    assert silent.status is CubeOutcomeStatus.OK
    assert silent.outputs["has_audio"] is False
    assert "-an" in ffmpeg.commands[0]

    ffmpeg.commands.clear()
    no_audio = (
        OverlayCube(
            probe=lambda _path, timeout=None: _facts(has_audio=False),
            ffmpeg=ffmpeg,
            font_loader=_font_loader,
        )
        .run(
            _item(source),
            {"output": "keep.mp4", "style": _style(), "audio": {"mode": "keep"}},
            context=context,
        )
        .outcomes[0]
    )
    assert no_audio.status is CubeOutcomeStatus.OK
    assert no_audio.outputs["has_audio"] is False
    assert "-an" in ffmpeg.commands[0]
    assert "0:a?" not in ffmpeg.commands[0]


def test_video_format_only_without_style_single_pass(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _video(tmp_path)
    ffmpeg = _FakeFfmpeg()
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(has_audio=False),
        ffmpeg=ffmpeg,
        font_loader=_font_loader,
    )

    outcome = cube.run(
        _item(source),
        {
            "output": "out.mp4",
            "format": {
                "width": 64,
                "height": 36,
                "crop": "pad",
                "fps": 24,
                "start": 0.5,
                "duration": 2,
                "crf": 20,
                "preset": "medium",
            },
        },
        context=context,
    ).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.outputs["has_audio"] is False
    assert len(ffmpeg.commands) == 1
    command = ffmpeg.commands[0]
    assert not any("[1:v]" in part for part in command)
    filters = command[command.index("-filter_complex") + 1]
    assert filters.startswith("[0:v]null,")
    assert "trim=start=0.5:duration=2" in filters
    assert "fps=24" in filters
    assert "scale=64:36:force_original_aspect_ratio=decrease" in filters
    assert "pad=64:36" in filters
    assert filters.endswith("format=yuv420p[v]")
    assert command[command.index("-preset") + 1] == "medium"
    assert command[command.index("-crf") + 1] == "20"
    assert "-an" in command

    ffmpeg.commands.clear()
    empty_style = cube.run(
        _item(source),
        {"output": "empty.mp4", "style": {}, "format": {"width": 32, "height": 32}},
        context=context,
    ).outcomes[0]
    assert empty_style.status is CubeOutcomeStatus.OK
    assert len(ffmpeg.commands) == 1


def test_image_format_dimensions_and_audio_forbidden(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _image(context.work_dir / "source.png")
    cube = OverlayCube(font_loader=_font_loader)

    outcome = cube.run(
        _item(source),
        {
            "output": "out.png",
            "format": {"width": 60, "height": 30, "crop": "pad", "fps": 99, "duration": 1},
        },
        context=context,
    ).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    with Image.open(context.work_dir / "out.png") as rendered:
        assert rendered.size == (60, 30)

    with pytest.raises(CubePermanentError):
        cube.run(
            _item(source),
            {"output": "out.png", "format": {"width": 60}, "audio": {"mode": "silent"}},
            context=context,
        )


def test_legacy_card_style_on_image_and_combined_with_blocks(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _image(context.work_dir / "source.png")
    legacy = {
        "font": "fonts/ui.ttf",
        "size": 0.08,
        "block1_y": 0.35,
        "block2_y": 0.7,
        "gap": 0.04,
        "hug_text": False,
        "keep_lines": True,
        "max_text_width": 0.8,
        "card_width": 0.8,
        "text_pad_x": 0.03,
        "cta_scale": 1.1,
        "cta_divider": True,
        "merge_blocks": False,
        "text_color": "#000000",
        "text_bg_color": "#FFFFFF",
        "text_bg_alpha": 255,
        "block2_bg": "#F0F0F0",
        "block2_text": "#111111",
        "block2_alpha": 240,
        "footer_text": "footer",
        "footer_note": "note",
        "footer_size": 0.04,
        "footer_color": "#FFFFFF",
        "footer_alpha": 200,
        "footer_gap": 0.02,
        "footer_accent": "#FF0000",
    }
    cube = OverlayCube(font_loader=_font_loader)
    texts = {"title": "Заголовок", "blocks": ["Первая строка", "CTA"]}
    outcome = cube.run(
        [CubeItem(key="a", inputs={"media": source, "texts": texts})],
        {"output": "legacy.png", "style": legacy},
        context=context,
    ).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    with Image.open(context.work_dir / "legacy.png") as rendered:
        pixels = list(rendered.convert("RGB").get_flattened_data())
    assert sum(1 for pixel in pixels if all(channel > 200 for channel in pixel)) > 100
    assert sum(1 for pixel in pixels if all(channel < 60 for channel in pixel)) > 0

    combined = dict(_style())
    combined.update(legacy)
    outcome = cube.run(
        _item(source, texts={"block1": "Текст", "block2": "CTA", "title": "Заголовок"}),
        {"output": "combined.png", "style": combined},
        context=context,
    ).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    assert (context.work_dir / "combined.png").is_file()


def test_music_mode_requires_item_audio_path_and_missing_audio_retries(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _video(tmp_path)
    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(has_audio=True),
        ffmpeg=_FakeFfmpeg(),
        font_loader=_font_loader,
    )
    config = {
        "output": "out.mp4",
        "style": _style(),
        "audio_input": "audio",
        "audio": {"mode": "music"},
    }
    missing_path = cube.run(_item(source), config, context=context).outcomes[0]
    assert missing_path.status is CubeOutcomeStatus.FAILED
    missing_file = cube.run(_item(source, audio="absent.mp3"), config, context=context).outcomes[0]
    assert missing_file.status is CubeOutcomeStatus.RETRY


def test_legacy_card_style_rejects_invalid_values(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _image(context.work_dir / "source.png")
    cube = OverlayCube(font_loader=_font_loader)
    outcome = cube.run(
        _item(source, texts={"block1": "Текст"}),
        {"output": "out.png", "style": {"text_bg_color": "red", "block1_y": 0.4}},
        context=context,
    ).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.FAILED


def _real_ffmpeg() -> str:
    return imageio_ffmpeg.get_ffmpeg_exe()


def _make_real_video(path: Path, *, with_audio: bool = True) -> None:
    command = [
        _real_ffmpeg(),
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=320x240:rate=15:duration=3",
    ]
    if with_audio:
        command += [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=3",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
        ]
    else:
        command += ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    command.append(str(path))
    subprocess.run(command, check=True, timeout=120)


def _make_real_audio(path: Path) -> None:
    subprocess.run(
        [
            _real_ffmpeg(),
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:duration=1",
            "-c:a",
            "libmp3lame",
            str(path),
        ],
        check=True,
        timeout=120,
    )


def _inspect_media(path: Path) -> tuple[int, int, float, float, bool]:
    result = subprocess.run(
        [_real_ffmpeg(), "-i", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    stderr = result.stderr
    video = next(line for line in stderr.splitlines() if "Video:" in line)
    dimensions = re.search(r"(?<![0-9A-Za-z])(\d{2,})x(\d{2,})(?![0-9A-Za-z])", video)
    assert dimensions is not None
    fps_match = re.search(r"(\d+(?:\.\d+)?) fps", video)
    assert fps_match is not None
    duration_match = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
    assert duration_match is not None
    duration = int(duration_match.group(1)) * 3600 + int(duration_match.group(2)) * 60
    duration += float(duration_match.group(3))
    return (
        int(dimensions.group(1)),
        int(dimensions.group(2)),
        float(fps_match.group(1)),
        duration,
        "Audio:" in stderr,
    )


def _make_real_long_video(path: Path, *, seconds: float = 7.5) -> None:
    subprocess.run(
        [
            _real_ffmpeg(),
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=size=160x120:rate=24:duration={seconds}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        timeout=120,
    )


def _audio_seconds(path: Path, work_dir: Path) -> float:
    extracted = work_dir / "audio-only.wav"
    subprocess.run(
        [
            _real_ffmpeg(),
            "-y",
            "-v",
            "error",
            "-i",
            str(path),
            "-vn",
            "-acodec",
            "pcm_s16le",
            str(extracted),
        ],
        check=True,
        timeout=120,
    )
    with wave.open(str(extracted), "rb") as wav:
        return wav.getnframes() / wav.getframerate()


def test_real_ffmpeg_keeps_full_video_and_caps_only_music(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = context.work_dir / "long.mp4"
    _make_real_long_video(source)
    music = context.work_dir / "music.mp3"
    _make_real_audio(music)

    def runner(command: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [_real_ffmpeg(), *command[1:]],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(
            width=160, height=120, has_audio=False, duration=7.5
        ),
        ffmpeg=runner,
        font_loader=_font_loader,
    )
    outcome = cube.run(
        _item(source, audio=music),
        {
            "output": "long-out.mp4",
            "style": _style(),
            "audio_input": "audio",
            "audio": {"mode": "music"},
        },
        context=context,
    ).outcomes[0]

    assert outcome.status is CubeOutcomeStatus.OK, outcome.reason
    output = context.work_dir / "long-out.mp4"
    _width, _height, _fps, duration, has_audio = _inspect_media(output)
    assert duration == pytest.approx(7.5, abs=0.2)
    assert has_audio is True
    assert _audio_seconds(output, context.work_dir) == pytest.approx(6.0, abs=0.2)


def test_real_ffmpeg_format_trim_overlay_and_audio_modes(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = context.work_dir / "clip.mp4"
    _make_real_video(source)
    music = context.work_dir / "music.mp3"
    _make_real_audio(music)
    calls: list[list[str]] = []

    def runner(command: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        return subprocess.run(
            [_real_ffmpeg(), *command[1:]],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(
            width=320, height=240, has_audio=True, duration=3.0
        ),
        ffmpeg=runner,
        font_loader=_font_loader,
    )
    old_output = context.work_dir / "music.mp4"
    old_output.write_bytes(b"old")
    outcome = cube.run(
        _item(
            source,
            audio=music,
            texts={"block1": "Hello", "block2": "CTA"},
        ),
        {
            "output": "music.mp4",
            "format": {
                "width": 160,
                "height": 120,
                "crop": "crop",
                "fps": 25,
                "start": 1,
                "duration": 1.5,
                "crf": 20,
                "preset": "veryfast",
            },
            "audio_input": "audio",
            "audio": {"mode": "music", "volume": 0.25, "fade_in": 0.7},
            "style": {
                "font": "fonts/ui.ttf",
                "size": 0.07,
                "block1_y": 0.4,
                "text_bg_color": "#FFFFFF",
                "text_bg_alpha": 220,
            },
        },
        context=context,
    ).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK, outcome.reason
    assert len(calls) == 1
    assert old_output.read_bytes() != b"old"
    assert not [path.name for path in context.work_dir.iterdir() if path.name.startswith(".music.")]
    width, height, fps, duration, has_audio = _inspect_media(old_output)
    assert (width, height, round(fps)) == (160, 120, 25)
    assert 1.2 <= duration <= 1.9
    assert has_audio is True

    keep_outcome = cube.run(
        _item(source),
        {
            "output": "keep.mp4",
            "format": {"width": 200, "height": 100, "crop": "pad", "start": 0.5, "duration": 1},
            "audio": {"mode": "keep"},
        },
        context=context,
    ).outcomes[0]
    assert keep_outcome.status is CubeOutcomeStatus.OK, keep_outcome.reason
    width, height, _fps, duration, has_audio = _inspect_media(context.work_dir / "keep.mp4")
    assert (width, height) == (200, 100)
    assert 0.7 <= duration <= 1.5
    assert has_audio is True

    silent_outcome = cube.run(
        _item(source),
        {
            "output": "silent.mp4",
            "format": {"width": 100, "height": 80},
            "audio": {"mode": "silent"},
        },
        context=context,
    ).outcomes[0]
    assert silent_outcome.status is CubeOutcomeStatus.OK, silent_outcome.reason
    width, height, _fps, _duration, has_audio = _inspect_media(context.work_dir / "silent.mp4")
    assert (width, height) == (100, 80)
    assert has_audio is False

    silent_source = context.work_dir / "silent-clip.mp4"
    _make_real_video(silent_source, with_audio=False)
    keep_no_audio_cube = OverlayCube(
        probe=lambda _path, timeout=None: _facts(
            width=320, height=240, has_audio=False, duration=3.0
        ),
        ffmpeg=runner,
        font_loader=_font_loader,
    )
    keep_no_audio = keep_no_audio_cube.run(
        _item(silent_source),
        {
            "output": "keep-no-audio.mp4",
            "format": {"width": 100, "height": 80},
            "audio": {"mode": "keep"},
        },
        context=context,
    ).outcomes[0]
    assert keep_no_audio.status is CubeOutcomeStatus.OK
    assert keep_no_audio.outputs["has_audio"] is False
    _width, _height, _fps, _duration, has_audio = _inspect_media(
        context.work_dir / "keep-no-audio.mp4"
    )
    assert has_audio is False


def test_modern_style_shared_keys_do_not_trigger_legacy_card(tmp_path: Path) -> None:
    style = _style(size=10, text_color="#00FF00")
    assert parse_legacy_card(style) is None
    assert parse_legacy_card({"size": 10, "text_color": "#000000"}) is not None

    context = _context(tmp_path)
    source = context.work_dir / "source.png"
    Image.new("RGB", (120, 100), (0, 0, 255)).save(source)
    cube = OverlayCube(font_loader=_font_loader)
    outcome = cube.run(
        [CubeItem(key="a", inputs={"media": source, "texts": {"title": "Заголовок", "n": 1}})],
        {"output": "out.png", "style": style},
        context=context,
    ).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    with Image.open(context.work_dir / "out.png") as rendered:
        # Legacy card default block1_y=0.62 would paint a white card around y=62.
        pixel = rendered.convert("RGB").getpixel((60, 62))
        assert pixel[2] > 50
        assert pixel[0] < 50


def _render_legacy(
    width: int,
    height: int,
    legacy: LegacyCardStyle,
    blocks: list[list[str]],
) -> Image.Image:
    return render_legacy_card(
        width,
        height,
        legacy,
        blocks,
        lambda _name, size: _font_loader("fonts/ui.ttf", size),
        "fonts/ui.ttf",
    )


def test_legacy_card_non_hug_geometry_line_height_and_radius() -> None:
    legacy = LegacyCardStyle(
        size=0.1,
        block1_y=0.5,
        text_pad_x=0.0,
        text_bg_color="#FFFFFF",
        text_bg_alpha=255,
        text_color="#000000",
    )
    rendered = _render_legacy(200, 200, legacy, [["A"]])
    alpha = rendered.getchannel("A")
    # base_px=20, line_px=int(20*1.28)=25, pad_y=6 -> height=37, top=81.
    # Pillow's rectangle includes both endpoints, so the alpha bbox is 38 px tall.
    assert alpha.getbbox() == (0, 81, 200, 119)
    # Non-hug legacy cards use radius 18, so the corner stays transparent.
    assert alpha.getpixel((0, 81)) == 0
    assert alpha.getpixel((0, 100)) == 255


def test_legacy_card_hug_geometry_floor_and_padding() -> None:
    legacy = LegacyCardStyle(
        size=0.05,
        block1_y=0.5,
        hug_text=True,
        text_bg_color="#FFFFFF",
        text_bg_alpha=255,
        text_color="#000000",
    )
    rendered = _render_legacy(200, 200, legacy, [["A"]])
    font = _font_loader("fonts/ui.ttf", 12)
    expected_width = int(font.getlength("A")) + 2 * 10
    expected_left = (200 - expected_width) // 2
    # floor=12 (not 18): line_px=15, pad_y=7 -> height=29, top=85.
    assert rendered.getchannel("A").getbbox() == (
        expected_left,
        85,
        expected_left + expected_width + 1,
        115,
    )


def test_legacy_card_second_block_uses_second_y_center() -> None:
    legacy = LegacyCardStyle(
        size=0.1,
        block1_y=0.2,
        gap=0.1,
        text_pad_x=0.0,
        text_bg_color="#FFFFFF",
        text_bg_alpha=255,
        text_color="#000000",
        block2_bg="#FF0000",
        block2_text="#FFFFFF",
        block2_alpha=255,
    )
    rendered = _render_legacy(200, 200, legacy, [["A"], ["B"]])
    rgba = rendered.convert("RGBA")
    red_points = [
        (x, y) for y in range(200) for x in range(200) if rgba.getpixel((x, y)) == (255, 0, 0, 255)
    ]
    assert red_points
    # Second block centre is (block1_y + gap) * height = 0.3 * 200 = 60;
    # height 37 -> top 41, bottom 78.
    assert min(y for _, y in red_points) == 41
    assert max(y for _, y in red_points) == 78


def test_legacy_card_fit_stack_raises_when_hug_stack_overflows() -> None:
    legacy = LegacyCardStyle(
        size=0.2,
        block1_y=0.5,
        hug_text=True,
        gap=0.5,
        text_bg_color="#FFFFFF",
        text_bg_alpha=255,
        text_color="#000000",
    )
    with pytest.raises(StyleError):
        _render_legacy(200, 200, legacy, [["A"], ["B"]])


def test_legacy_card_wrap_joins_block_lines_and_chunks_long_words() -> None:
    font = _font_loader("fonts/ui.ttf", 20)
    joined_limit = int(font.getlength("aaa bbb")) + 1
    legacy = LegacyCardStyle(
        size=0.1,
        block1_y=0.5,
        text_bg_color="#FFFFFF",
        text_bg_alpha=255,
        text_color="#000000",
        max_text_width=joined_limit / 200,
    )
    joined = _render_legacy(200, 200, legacy, [["aaa", "bbb"]])
    height_one_line = int(20 * 1.28) + 2 * (20 // 3)
    joined_bbox = joined.getchannel("A").getbbox()
    assert joined_bbox[1] == 81
    assert joined_bbox[3] - joined_bbox[1] == height_one_line + 1

    limit = 100
    char_width = font.getlength("x")
    max_chars = int(limit / char_width)
    word = "x" * (max_chars * 2 + 1)
    legacy_chunks = LegacyCardStyle(
        size=0.1,
        block1_y=0.5,
        text_bg_color="#FFFFFF",
        text_bg_alpha=255,
        text_color="#000000",
        max_text_width=limit / 200,
    )
    chunked = _render_legacy(200, 200, legacy_chunks, [[word]])
    expected_height = int(20 * 1.28) * 3 + 2 * (20 // 3)
    bbox = chunked.getchannel("A").getbbox()
    assert bbox[3] - bbox[1] == expected_height + 1


def test_legacy_card_keep_lines_fits_one_font_for_all_blocks() -> None:
    width, height = 200, 300
    base_px = 100
    floor = 20
    limit = 200
    floor_font = _font_loader("fonts/ui.ttf", floor)
    long_text = "x" * max(1, int(limit / floor_font.getlength("x")))
    fitted = base_px
    while fitted > floor and _font_loader("fonts/ui.ttf", fitted).getlength(long_text) > limit:
        fitted -= 1
    assert fitted < base_px
    legacy = LegacyCardStyle(
        size=0.5,
        block1_y=0.5,
        keep_lines=True,
        text_pad_x=0.0,
        text_bg_color="#FFFFFF",
        text_bg_alpha=255,
        text_color="#000000",
        block2_bg="#FF0000",
        block2_text="#FFFFFF",
        block2_alpha=255,
        max_text_width=1.0,
    )
    rendered = _render_legacy(width, height, legacy, [[long_text], ["B"]])
    rgba = rendered.convert("RGBA")
    red_points = [
        (x, y)
        for y in range(height)
        for x in range(width)
        if rgba.getpixel((x, y)) == (255, 0, 0, 255)
    ]
    assert red_points
    expected_cta_px = int(fitted * legacy.cta_scale)
    expected_line_px = int(fitted * legacy.cta_scale * 1.28)
    expected_height = expected_line_px + 2 * (expected_cta_px // 3)
    assert max(y for _, y in red_points) - min(y for _, y in red_points) + 1 == (
        expected_height + 1
    )


def _style53(**overrides: Any) -> dict[str, Any]:
    """Build the style-53 contract: main stroked text plus a punch plate."""
    style: dict[str, Any] = {
        "font": "Montserrat-Black.ttf",
        "colors": {
            "white": "#ffffff",
            "black": "#000000",
            "plate": "rgba(10,10,10,255)",
        },
        "line_height": 1.12,
        "blocks": [
            {
                "x": 55,
                "y": 205,
                "width": 970,
                "height": 1285,
                "size": 108,
                "min_size": 54,
                "template": "{title}",
                "color": "white",
                "align": "center",
                "vertical_align": "bottom",
                "line_height": 1.12,
                "stroke": {"color": "black", "scale": 0.15, "min_width": 4},
                "shadow": {"dx": 2, "dy": 5, "alpha": 120},
            },
            {
                "x": 55,
                "y": 1503,
                "width": 970,
                "height": 97,
                "size": 58,
                "template": "{punch}",
                "color": "white",
                "align": "center",
                "line_height": 1.12,
                "background": {
                    "color": "plate",
                    "radius": 22,
                    "outline": "white",
                    "stroke": 3,
                    "padding": [28, 16],
                },
            },
        ],
        "decorations": [],
    }
    style.update(overrides)
    return style


def _recording_loader(
    calls: list[tuple[str, int]],
) -> Any:
    def load(source: str | Path, size: float) -> Any:
        calls.append((str(source), int(round(size))))
        return ImageFont.load_default(size=max(1, int(round(size))))

    return load


def _scan_colors(
    layer: Image.Image,
) -> tuple[
    list[tuple[int, int]],
    list[tuple[int, int]],
    list[tuple[int, int]],
    list[tuple[int, int]],
]:
    """Collect opaque black, opaque white, shadow-alpha and plate pixels."""
    black: list[tuple[int, int]] = []
    white: list[tuple[int, int]] = []
    shadow: list[tuple[int, int]] = []
    plate: list[tuple[int, int]] = []
    pixels = layer.load()
    for y in range(layer.height):
        for x in range(layer.width):
            pixel = pixels[x, y]
            if pixel == (0, 0, 0, 255):
                black.append((x, y))
            elif pixel == (255, 255, 255, 255):
                white.append((x, y))
            elif pixel == (0, 0, 0, 120):
                shadow.append((x, y))
            elif pixel == (10, 10, 10, 255):
                plate.append((x, y))
    return black, white, shadow, plate


def _row_bands(points: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Group pixel rows into contiguous bands."""
    bands: list[tuple[int, int]] = []
    for y in sorted({y for _, y in points}):
        if bands and y == bands[-1][1] + 1:
            bands[-1] = (bands[-1][0], y)
        else:
            bands.append((y, y))
    return bands


def _left_edge(layer: Image.Image, y: int, start: int = 300, end: int = 780) -> int:
    pixels = layer.load()
    for x in range(start, end):
        if pixels[x, y][3] == 255:
            return x
    raise AssertionError(f"нет непрозрачных пикселей в строке {y}")


def test_style53_dto_contract() -> None:
    style = parse_style(_style53())
    main, punch = style.blocks

    assert style.line_height == pytest.approx(1.12)
    assert len(style.blocks) == 2
    assert style.decorations == ()
    assert main.font == "Montserrat-Black.ttf"
    assert main.size == 108
    assert main.min_size == 54
    assert main.line_height == pytest.approx(1.12)
    assert main.align == "center"
    assert main.vertical_align == "bottom"
    assert (main.x, main.width) == (55, 970)
    assert (main.y, main.y + main.height) == (205, 1490)
    assert main.stroke is not None
    assert main.stroke.width_for(108) == pytest.approx(16.2)
    assert main.stroke.width_for(54) == pytest.approx(8.1)
    assert main.shadow is not None
    assert (main.shadow.dx, main.shadow.dy, main.shadow.alpha) == (2, 5, 120)

    assert punch.y + punch.height == 1600
    assert punch.y - (main.y + main.height) == 13
    assert punch.background is not None
    assert punch.background.color == "plate"
    assert punch.background.radius == 22
    assert punch.background.outline == "white"
    assert punch.background.stroke == 3
    assert punch.background.padding == (28, 16)
    assert all("status" not in block.template for block in style.blocks)


def test_style53_render_stroke_shadow_fit_and_punch_plate() -> None:
    calls: list[tuple[str, int]] = []
    style = parse_style(_style53())

    layer = render_layer(
        1080,
        1920,
        style,
        {"title": "W" * 40, "punch": "Пиши мне"},
        _recording_loader(calls),
    )

    sizes = [size for _source, size in calls]
    assert max(sizes) == 108
    assert 58 in sizes
    assert min(sizes) == 54

    black, white, shadow, plate = _scan_colors(layer)
    black_main = [(x, y) for x, y in black if y < 1495]
    white_main = [(x, y) for x, y in white if y < 1495]
    assert black_main, "обводка основного текста не нарисована"
    assert white_main, "заливка основного текста не нарисована"
    assert min(y for _, y in black_main) >= 205
    assert max(y for _, y in black_main) <= 1490
    assert min(y for _, y in white_main) >= 205
    assert len(_row_bands(white_main)) == 3, "длинный текст должен переноситься после fit"
    assert shadow, "тень текста не нарисована"

    plate_fill = [(x, y) for x, y in plate if y >= 1495]
    assert plate_fill, "плашка панча не нарисована"
    assert min(y for _, y in plate_fill) == 1506
    assert max(y for _, y in plate_fill) == 1597

    pixels = layer.load()
    span = [
        y
        for y in range(1495, 1650)
        if pixels[540, y][3] == 255 and pixels[540, y][:3] in {(10, 10, 10), (255, 255, 255)}
    ]
    assert span[0] == 1503
    assert span[-1] == 1600
    assert span[0] - (style.blocks[0].y + style.blocks[0].height) == 13
    assert pixels[540, 1503][:3] == (255, 255, 255)
    assert _left_edge(layer, 1503) > _left_edge(layer, 1550)
    assert any(1506 <= y <= 1597 for _x, y in white)


def test_style53_fit_keeps_short_text_and_wraps_explicit_lines() -> None:
    calls: list[tuple[str, int]] = []
    style = parse_style(_style53())
    layer = render_layer(
        1080,
        1920,
        style,
        {"title": "Привет", "punch": "Пиши"},
        _recording_loader(calls),
    )
    sizes = [size for _source, size in calls]
    assert 108 in sizes
    assert 54 not in sizes

    calls.clear()
    layer = render_layer(
        1080,
        1920,
        style,
        {"title": "Раз\nДва", "punch": "Пиши"},
        _recording_loader(calls),
    )
    _black, white, _shadow, _plate = _scan_colors(layer)
    assert len(_row_bands([(x, y) for x, y in white if y < 1495])) == 2

    calls.clear()
    layer = render_layer(
        1080,
        1920,
        style,
        {"title": "W" * 10, "punch": "Пиши"},
        _recording_loader(calls),
    )
    sizes = [size for _source, size in calls]
    assert 54 < min(sizes) < 108
    _black, white, _shadow, _plate = _scan_colors(layer)
    assert len(_row_bands([(x, y) for x, y in white if y < 1495])) == 1


def test_style53_emoji_font_and_missing_font_are_safe() -> None:
    style = parse_style(_style53(emoji_font="fonts/emoji.ttf"))
    assert style.emoji_font == "fonts/emoji.ttf"
    calls: list[tuple[str, int]] = []
    emoji_calls: list[int] = []

    def emoji_for(size: float) -> Any:
        emoji_calls.append(int(round(size)))
        return ImageFont.load_default(size=max(1, int(round(size))))

    layer = render_layer(
        1080,
        1920,
        style,
        {"title": "Привет 🥰", "punch": "Пиши 🤗"},
        _recording_loader(calls),
        emoji_font_for=emoji_for,
    )
    assert emoji_calls
    assert layer.getbbox() is not None

    def broken_emoji(_size: float) -> Any:
        raise OSError("emoji font is absent")

    fallback = render_layer(
        1080,
        1920,
        style,
        {"title": "Привет 🥰", "punch": "Пиши 🤗"},
        _recording_loader([]),
        emoji_font_for=broken_emoji,
    )
    assert fallback.getbbox() is not None


def test_style53_cube_resolves_montserrat_and_missing_font_fails(tmp_path: Path) -> None:
    context = _context(tmp_path)
    (context.work_dir / "Montserrat-Black.ttf").write_bytes(b"fake font")
    source = context.work_dir / "source.png"
    Image.new("RGB", (1080, 1920), (255, 255, 255)).save(source)
    cube = OverlayCube(font_loader=_font_loader)

    outcome = cube.run(
        [
            CubeItem(
                key="a",
                inputs={"media": source, "texts": {"title": "W" * 40, "punch": "Пиши мне"}},
            )
        ],
        {"output": "style53.png", "style": _style53()},
        context=context,
    ).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK, outcome.reason
    with Image.open(context.work_dir / "style53.png") as rendered:
        assert rendered.size == (1080, 1920)
        assert rendered.convert("RGBA").getpixel((540, 1580))[:3] == (10, 10, 10)

    def broken_font(_source: str | Path, _size: float) -> Any:
        raise OSError("font is absent")

    missing = (
        OverlayCube(font_loader=broken_font)
        .run(
            _item(source, texts={"title": "Текст", "punch": "Пиши"}),
            {
                "output": "missing.png",
                "style": _style53(font="Montserrat-Black-Missing.ttf"),
            },
            context=context,
        )
        .outcomes[0]
    )
    assert missing.status is CubeOutcomeStatus.FAILED
    assert "шрифт" in str(missing.reason)
    assert not (context.work_dir / "missing.png").exists()


def test_overlay_rgba_colors_and_old_background_still_work(tmp_path: Path) -> None:
    palette = {"plate": "#0a0a0a", "alias": "plate"}
    assert resolve_color("rgba(10,10,10)", palette, "c") == (10, 10, 10, 255)
    assert resolve_color("rgba(10,10,10,0.5)", {}, "c") == (10, 10, 10, 128)
    assert resolve_color("rgba(10,10,10,120)", {}, "c") == (10, 10, 10, 120)
    assert resolve_color("rgb(1, 2, 3)", {}, "c") == (1, 2, 3, 255)
    assert resolve_color("alias", palette, "c") == (10, 10, 10, 255)
    with pytest.raises(StyleError):
        resolve_color("rgba(300,0,0)", {}, "c")

    old_style = {
        "font": "fonts/ui.ttf",
        "blocks": [
            {
                "x": 0,
                "y": 0,
                "width": 20,
                "height": 20,
                "size": 10,
                "template": "{title}",
                "color": "#000000",
                "background": "#ffffff",
            }
        ],
    }
    old = parse_style(old_style)
    assert isinstance(old.blocks[0].background, OverlayBackground)
    assert old.blocks[0].background.color == "#ffffff"

    decorated = parse_style(
        {
            "font": "fonts/ui.ttf",
            "blocks": [
                {
                    "x": 0,
                    "y": 0,
                    "width": 100,
                    "height": 100,
                    "size": 10,
                    "template": "{title}",
                    "color": "#000000",
                }
            ],
            "decorations": [
                {
                    "type": "text",
                    "x": 0,
                    "y": 0,
                    "width": 100,
                    "height": 20,
                    "size": 12,
                    "template": "{title}",
                    "color": "#000000",
                    "stroke": {"color": "#000000", "width": 2},
                    "shadow": {"dx": 1, "dy": 2, "alpha": 90},
                }
            ],
        }
    )
    decoration = decorated.decorations[0]
    assert decoration.text_stroke is not None
    assert decoration.text_stroke.width == 2
    assert decoration.shadow is not None
    assert (decoration.shadow.dx, decoration.shadow.dy, decoration.shadow.alpha) == (1, 2, 90)

    context = _context(tmp_path)
    source = _image(context.work_dir / "source.png")
    outcome = (
        OverlayCube(font_loader=_font_loader)
        .run(
            _item(source, texts={"title": "X"}),
            {"output": "old.png", "style": old_style},
            context=context,
        )
        .outcomes[0]
    )
    assert outcome.status is CubeOutcomeStatus.OK
    with Image.open(context.work_dir / "old.png") as rendered:
        assert rendered.convert("RGBA").getpixel((5, 5))[:3] == (255, 255, 255)
