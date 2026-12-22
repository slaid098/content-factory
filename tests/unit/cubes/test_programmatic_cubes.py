"""Programmatic supplier cubes: deterministic background and master video."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import imageio_ffmpeg
import pytest
from PIL import Image

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcomeStatus,
)
from content_factory.services.cubes import BackgroundCube, ProceduralVideoCube
from content_factory.services.cubes import background as background_module
from content_factory.services.cubes._local import probe_video

_MAX_SEED = (1 << 48) - 1


def _context(tmp_path: Path, *, owner: str = "supplier/programmatic") -> CubeContext:
    work = tmp_path / "work"
    data = tmp_path / "data"
    work.mkdir(exist_ok=True)
    data.mkdir(exist_ok=True)
    return CubeContext(
        data_dir=data,
        work_dir=work,
        owner_id=owner,
        variant_id="video",
        content_type="video",
    )


def _item(key: str = "item-1", **inputs: Any) -> CubeItem:
    return CubeItem(key=key, inputs=inputs)


def _background(
    context: CubeContext,
    item: CubeItem,
    **overrides: Any,
) -> dict[str, Any]:
    config: dict[str, Any] = {"style": "night_glass", "width": 48, "height": 64, "seed": 11}
    config.update(overrides)
    outcome = BackgroundCube().run([item], config, context=context).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    return dict(outcome.outputs)


def _png(context: CubeContext, name: str = "source.png", size: tuple[int, int] = (96, 128)) -> Path:
    path = context.work_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (20, 40, 60)).save(path, format="PNG")
    return path


def _real_ffmpeg(command: list[str]) -> subprocess.CompletedProcess[str]:
    executable = imageio_ffmpeg.get_ffmpeg_exe()
    return subprocess.run(
        [executable, *command[1:]],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


class _FakeFfmpeg:
    """Fake ffmpeg port that writes output bytes or fails."""

    def __init__(self, *, fail: bool = False, error: Exception | None = None) -> None:
        self.commands: list[list[str]] = []
        self.fail = fail
        self.error = error

    def __call__(self, command: list[str]) -> object:
        self.commands.append(list(command))
        if self.error is not None:
            raise self.error
        if self.fail:
            return subprocess.CompletedProcess(command, 1, "", "boom")
        Path(command[-1]).write_bytes(b"fake-mp4")
        return subprocess.CompletedProcess(command, 0, "", "")


def _probe(path: Path) -> dict[str, Any]:
    ffprobe = shutil.which("ffprobe")
    assert ffprobe is not None, "ffprobe is required for the master video test"
    completed = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(completed.stdout)


def test_background_is_deterministic_and_covers_all_styles(tmp_path: Path) -> None:
    context = _context(tmp_path)
    first = _background(context, _item("a"), style="night_glass", seed=123)
    second = _background(context, _item("b"), style="night_glass", seed=123)
    assert Path(first["media"]).read_bytes() == Path(second["media"]).read_bytes()
    assert first["path"] != second["path"]
    other_seed = _background(context, _item("c"), style="night_glass", seed=124)
    assert Path(first["media"]).read_bytes() != Path(other_seed["media"]).read_bytes()
    for style in ("night_glass", "velvet", "graphite"):
        outputs = _background(context, _item(f"style-{style}"), style=style, width=40, height=56)
        assert outputs["style"] == style
        assert outputs["seed"] == 11
        assert outputs["width"] == 40 and outputs["height"] == 56
        assert Path(outputs["media"]).is_absolute()
        digest = hashlib.sha256(f"style-{style}".encode()).hexdigest()[:16]
        assert outputs["path"] == f"background/{digest}.png"
        with Image.open(outputs["media"]) as image:
            assert image.format == "PNG"
            assert image.size == (40, 56)


def test_background_solid_style_and_grain_clamp(tmp_path: Path) -> None:
    context = _context(tmp_path)
    style = {
        "name": "velvet",
        "top": "#123456",
        "bottom": "#123456",
        "glow": "#123456",
        "accent": "#123456",
        "grain": 0,
    }
    outputs = _background(context, _item("solid"), style=style, width=32, height=24)
    with Image.open(outputs["media"]) as image:
        rgb = image.convert("RGB")
        assert rgb.getextrema() == ((0x12, 0x12), (0x34, 0x34), (0x56, 0x56))
    clamped = _background(
        context,
        _item("clamped"),
        style={**style, "grain": 9},
    )
    assert clamped["style"] == "velvet"
    assert Path(clamped["media"]).is_file()


def test_background_default_seed_is_stable_and_derived(tmp_path: Path) -> None:
    context = _context(tmp_path)
    first = _background(context, _item("same"), seed=None)
    second = _background(context, _item("same"), seed=None)
    other = _background(context, _item("other"), seed=None)
    other_variant = _context(tmp_path, owner="supplier/other")
    variant = _background(other_variant, _item("same"), seed=None)
    assert first["seed"] == second["seed"]
    assert 1 <= int(first["seed"]) <= _MAX_SEED
    assert first["seed"] != other["seed"]
    assert first["seed"] != variant["seed"]
    assert Path(first["media"]).read_bytes() == Path(second["media"]).read_bytes()


def test_background_custom_output_is_idempotent_and_ignores_no_temp(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    first = _background(context, _item("a"), output="nested/custom.png")
    second = _background(context, _item("a"), output="nested/custom.png")
    assert first["path"] == "nested/custom.png" == second["path"]
    target = context.work_dir / "nested" / "custom.png"
    assert first["media"] == str(target.resolve())
    assert target.is_file()
    leftovers = [path.name for path in target.parent.iterdir() if path.name != "custom.png"]
    assert leftovers == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"style": "unknown"},
        {"style": {"top": "#000000"}},
        {"style": {"name": "velvet", "top": "red"}},
        {"style": {"name": "velvet", "grain": "bad"}},
        {"style": 42},
        {"width": 1},
        {"width": 8193},
        {"height": 2.5},
        {"width": True},
        {"seed": 0},
        {"seed": _MAX_SEED + 1},
        {"output": "/abs.png"},
        {"output": "../escape.png"},
        {"output": "nested/image.jpg"},
        {"extra": 1},
    ],
)
def test_background_rejects_invalid_config(tmp_path: Path, overrides: dict[str, Any]) -> None:
    context = _context(tmp_path)
    config: dict[str, Any] = {"style": "velvet", "width": 32, "height": 32}
    config.update(overrides)
    with pytest.raises(CubePermanentError):
        BackgroundCube().run([_item()], config, context=context)


def test_background_rejects_output_symlink_and_returns_retry_on_render_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _context(tmp_path)
    target = context.work_dir / "out.png"
    target.symlink_to(context.work_dir / "elsewhere.png")
    with pytest.raises(CubePermanentError):
        BackgroundCube().run(
            [_item()],
            {"style": "graphite", "width": 32, "height": 32, "output": "out.png"},
            context=context,
        )

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("render failed")

    monkeypatch.setattr(background_module, "render_background", boom)
    outcome = (
        BackgroundCube()
        .run(
            [_item()],
            {"style": "graphite", "width": 32, "height": 32},
            context=context,
        )
        .outcomes[0]
    )
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert outcome.reason and "render failed" in outcome.reason


def test_procedural_video_real_master_ffprobe(tmp_path: Path) -> None:
    context = _context(tmp_path)
    background = _background(context, _item("clip"), width=96, height=128, seed=5)
    cube = ProceduralVideoCube(ffmpeg=_real_ffmpeg)
    outcome = cube.run(
        [_item("clip", media=background["media"])],
        {"frames": 12, "fps": 12, "crf": 15, "preset": "veryfast", "fade": 0.25},
        context=context,
    ).outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    outputs = outcome.outputs
    assert outputs["width"] == 96 and outputs["height"] == 128
    assert outputs["fps"] == 12 and outputs["frames"] == 12
    assert outputs["duration"] == 1.0
    assert outputs["has_audio"] is False
    assert outputs["path"].startswith("video/") and outputs["path"].endswith(".mp4")
    media = Path(outputs["media"])
    assert media.is_file() and media.is_absolute()
    facts = probe_video(media, timeout=60)
    assert facts.has_video and not facts.has_audio
    assert (facts.width, facts.height) == (96, 128)
    assert facts.duration is not None and abs(facts.duration - 1.0) < 0.15
    payload = _probe(media)
    streams = payload["streams"]
    video = next(stream for stream in streams if stream["codec_type"] == "video")
    assert video["r_frame_rate"] in {"12/1", "24/2"}
    assert video["codec_name"] == "h264"
    assert video["pix_fmt"] == "yuv420p"
    assert not [stream for stream in streams if stream["codec_type"] == "audio"]
    assert media.read_bytes()[4:8] == b"ftyp"
    assert b"moov" in media.read_bytes()


def test_procedural_video_uses_source_size_and_scale_command(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _png(context, "bg.png", (80, 120))
    ffmpeg = _FakeFfmpeg()
    cube = ProceduralVideoCube(ffmpeg=ffmpeg)
    default = cube.run(
        [_item("a", media=str(source))],
        {"frames": 10, "fps": 5},
        context=context,
    ).outcomes[0]
    assert default.status is CubeOutcomeStatus.OK
    assert (default.outputs["width"], default.outputs["height"]) == (80, 120)
    command = ffmpeg.commands[0]
    filters = command[command.index("-vf") + 1]
    assert "zoompan=z='1.03+0.025*on/10'" in filters
    assert "s=80x120:fps=5" in filters
    assert "fade=t=in:st=0:d=0.25" in filters
    assert "format=yuv420p" in filters
    assert "-an" in command and "+faststart" in command
    assert command[command.index("-crf") + 1] == "12"
    assert command[command.index("-preset") + 1] == "medium"
    assert command[command.index("-t") + 1] == "2.000"

    scaled = cube.run(
        [_item("b", media=str(source))],
        {"frames": 10, "fps": 5, "width": 160, "height": 240},
        context=context,
    ).outcomes[0]
    assert scaled.status is CubeOutcomeStatus.OK
    assert (scaled.outputs["width"], scaled.outputs["height"]) == (160, 240)
    scaled_filters = ffmpeg.commands[1][ffmpeg.commands[1].index("-vf") + 1]
    assert "s=160x240:fps=5" in scaled_filters


def test_procedural_video_idempotent_distinct_items_and_temp_cleanup(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _png(context)
    ffmpeg = _FakeFfmpeg()
    cube = ProceduralVideoCube(ffmpeg=ffmpeg)
    config = {"frames": 6, "fps": 6}
    first = cube.run([_item("a", media=str(source))], config, context=context).outcomes[0]
    other = cube.run([_item("b", media=str(source))], config, context=context).outcomes[0]
    repeat = cube.run([_item("a", media=str(source))], config, context=context).outcomes[0]
    assert first.status is other.status is repeat.status is CubeOutcomeStatus.OK
    assert first.outputs["path"] != other.outputs["path"]
    assert first.outputs["path"] == repeat.outputs["path"]
    assert Path(first.outputs["media"]).read_bytes() == b"fake-mp4"
    video_dir = context.work_dir / "video"
    assert sorted(path.name for path in video_dir.iterdir()) == sorted(
        [Path(first.outputs["path"]).name, Path(other.outputs["path"]).name]
    )


@pytest.mark.parametrize(
    ("key", "config"),
    [
        ("missing-frames", {"fps": 12}),
        ("frames", {"frames": 1, "fps": 12}),
        ("frames-bool", {"frames": True, "fps": 12}),
        ("fps", {"frames": 12, "fps": 0}),
        ("width-odd", {"frames": 12, "fps": 12, "width": 3}),
        ("width-zero", {"frames": 12, "fps": 12, "width": 0}),
        ("height-big", {"frames": 12, "fps": 12, "height": 8194}),
        ("crf-high", {"frames": 12, "fps": 12, "crf": 52}),
        ("crf-low", {"frames": 12, "fps": 12, "crf": -1}),
        ("preset", {"frames": 12, "fps": 12, "preset": "turbo"}),
        ("fade", {"frames": 12, "fps": 12, "fade": -0.1}),
        ("zoom-start", {"frames": 12, "fps": 12, "zoom_start": -1}),
        ("zoom-delta", {"frames": 12, "fps": 12, "zoom_delta": -0.1}),
        ("output-suffix", {"frames": 12, "fps": 12, "output": "out.png"}),
        ("output-abs", {"frames": 12, "fps": 12, "output": "/tmp/out.mp4"}),
        ("output-escape", {"frames": 12, "fps": 12, "output": "../out.mp4"}),
        ("unknown", {"frames": 12, "fps": 12, "extra": 1}),
    ],
)
def test_procedural_video_rejects_invalid_config(
    tmp_path: Path,
    key: str,
    config: dict[str, Any],
) -> None:
    context = _context(tmp_path)
    source = _png(context)
    with pytest.raises(CubePermanentError):
        ProceduralVideoCube(ffmpeg=_FakeFfmpeg()).run(
            [_item(key, media=str(source))], config, context=context
        )


def test_procedural_video_rejects_bad_input_type_symlink_and_outside(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _png(context)
    jpeg = context.work_dir / "source.jpg"
    Image.new("RGB", (32, 32), (1, 2, 3)).save(jpeg, format="JPEG")
    link = context.work_dir / "link.png"
    link.symlink_to(source)
    outside = tmp_path / "outside.png"
    outside.write_bytes(source.read_bytes())
    odd = _png(context, "odd.png", (33, 32))
    config = {"frames": 4, "fps": 4}
    cube = ProceduralVideoCube(ffmpeg=_FakeFfmpeg())
    for item in (
        CubeItem(key="absent-input"),
        CubeItem(key="bad-type", inputs={"media": 123}),
        CubeItem(key="jpeg", inputs={"media": str(jpeg)}),
        CubeItem(key="symlink", inputs={"media": str(link)}),
        CubeItem(key="outside", inputs={"media": str(outside)}),
        CubeItem(key="odd", inputs={"media": str(odd)}),
    ):
        with pytest.raises(CubePermanentError):
            cube.run([item], config, context=context)


@pytest.mark.parametrize("kind", ["missing", "empty", "broken"])
def test_procedural_video_missing_or_broken_png_is_retry(tmp_path: Path, kind: str) -> None:
    context = _context(tmp_path)
    path = context.work_dir / f"{kind}.png"
    if kind == "empty":
        path.write_bytes(b"")
    elif kind == "broken":
        path.write_bytes(b"not a png at all")
    outcome = (
        ProceduralVideoCube(ffmpeg=_FakeFfmpeg())
        .run(
            [_item(kind, media=str(path))],
            {"frames": 4, "fps": 4},
            context=context,
        )
        .outcomes[0]
    )
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert outcome.reason


def test_procedural_video_rejects_output_symlink(tmp_path: Path) -> None:
    context = _context(tmp_path)
    source = _png(context)
    link = context.work_dir / "out.mp4"
    link.symlink_to(context.work_dir / "other.mp4")
    with pytest.raises(CubePermanentError):
        ProceduralVideoCube(ffmpeg=_FakeFfmpeg()).run(
            [_item("a", media=str(source))],
            {"frames": 4, "fps": 4, "output": "out.mp4"},
            context=context,
        )


@pytest.mark.parametrize(
    "ffmpeg",
    [
        _FakeFfmpeg(fail=True),
        _FakeFfmpeg(error=OSError("ffmpeg missing")),
        _FakeFfmpeg(error=subprocess.TimeoutExpired("ffmpeg", 1)),
    ],
)
def test_procedural_video_ffmpeg_failure_is_retry_and_keeps_output(
    tmp_path: Path,
    ffmpeg: _FakeFfmpeg,
) -> None:
    context = _context(tmp_path)
    source = _png(context)
    target = context.work_dir / "out.mp4"
    target.write_bytes(b"old output")
    outcome = (
        ProceduralVideoCube(ffmpeg=ffmpeg)
        .run(
            [_item("a", media=str(source))],
            {"frames": 4, "fps": 4, "output": "out.mp4"},
            context=context,
        )
        .outcomes[0]
    )
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert outcome.reason
    assert target.read_bytes() == b"old output"
    leftovers = [path.name for path in context.work_dir.iterdir() if path.name.startswith(".out.")]
    assert leftovers == []


def test_procedural_video_ffmpeg_failure_isolated_per_item(tmp_path: Path) -> None:
    context = _context(tmp_path)
    good = _png(context, "good.png")
    bad = _png(context, "bad.png")

    def selective(command: list[str]) -> object:
        if "bad.png" in command[command.index("-i") + 1]:
            return subprocess.CompletedProcess(command, 1, "", "bad input")
        Path(command[-1]).write_bytes(b"good-mp4")
        return subprocess.CompletedProcess(command, 0, "", "")

    outcomes = (
        ProceduralVideoCube(ffmpeg=selective)
        .run(
            [
                _item("good", media=str(good)),
                _item("bad", media=str(bad)),
            ],
            {"frames": 4, "fps": 4},
            context=context,
        )
        .outcomes
    )
    by_key = {outcome.key: outcome for outcome in outcomes}
    assert by_key["good"].status is CubeOutcomeStatus.OK
    assert by_key["bad"].status is CubeOutcomeStatus.RETRY
    assert by_key["bad"].reason and "bad input" in by_key["bad"].reason
    assert all(outcome.status is not CubeOutcomeStatus.FAILED for outcome in outcomes)
