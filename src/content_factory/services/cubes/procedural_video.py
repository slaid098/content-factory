"""Local ``procedural_video`` cube: silent master MP4 from a PNG background."""

from __future__ import annotations

import contextlib
import hashlib
import math
import os
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.services.cubes._local import InputPathError, resolve_input_path
from content_factory.services.cubes._shared import (
    _ArtifactError,
    parse_output_destination,
    resolve_work_destination,
)
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.validation import validate_unique_items

_MIN_SIZE = 2
_MAX_SIZE = 8192
_DEFAULT_CRF = 12
_DEFAULT_PRESET = "medium"
_DEFAULT_FADE = 0.25
_DEFAULT_ZOOM_START = 1.03
_DEFAULT_ZOOM_DELTA = 0.025
_CONFIG_KEYS = frozenset(
    {
        "frames",
        "fps",
        "width",
        "height",
        "crf",
        "preset",
        "fade",
        "zoom_start",
        "zoom_delta",
        "output",
    }
)
_X264_PRESETS = frozenset(
    {
        "ultrafast",
        "superfast",
        "veryfast",
        "faster",
        "fast",
        "medium",
        "slow",
        "slower",
        "veryslow",
        "placebo",
    }
)
_FILE_MODE = 0o644
_MAX_STDERR = 400

_PROCEDURAL_PASSPORT = CubePassport(
    name="procedural_video",
    work_type=WorkType.LOCAL,
    description="Беззвучный базовый видеомастер из PNG фона без текста и оверлея.",
)


class _RetryInput(Exception):
    """Input media failure that maps to a retry outcome."""


@dataclass(frozen=True, slots=True)
class _VideoConfig:
    """Validated ``procedural_video`` cube config."""

    frames: int
    fps: int
    width: int | None
    height: int | None
    crf: int
    preset: str
    fade: float
    zoom_start: float
    zoom_delta: float
    output: str | None


def _parse_config(raw: Mapping[str, Any]) -> _VideoConfig:
    """Parse and validate ``procedural_video`` config."""
    if not isinstance(raw, Mapping):
        raise CubePermanentError("config кубика procedural_video должен быть словарём")
    unknown = sorted(str(key) for key in raw if key not in _CONFIG_KEYS)
    if unknown:
        raise CubePermanentError(f"config.procedural_video: неизвестные ключи {', '.join(unknown)}")
    frames = _min_int(raw.get("frames"), "config.frames", 2)
    fps = _min_int(raw.get("fps"), "config.fps", 1)
    width = _optional_dimension(raw.get("width"), "config.width")
    height = _optional_dimension(raw.get("height"), "config.height")
    crf = _crf(raw.get("crf", _DEFAULT_CRF))
    preset = _preset(raw.get("preset", _DEFAULT_PRESET))
    fade = _number(raw.get("fade", _DEFAULT_FADE), "config.fade", minimum=0.0)
    zoom_start = _number(
        raw.get("zoom_start", _DEFAULT_ZOOM_START), "config.zoom_start", minimum=0.0, strict=True
    )
    zoom_delta = _number(
        raw.get("zoom_delta", _DEFAULT_ZOOM_DELTA), "config.zoom_delta", minimum=0.0
    )
    try:
        output = parse_output_destination(raw.get("output"), ".mp4")
    except _ArtifactError as ex:
        raise CubePermanentError(str(ex)) from ex
    return _VideoConfig(
        frames=frames,
        fps=fps,
        width=width,
        height=height,
        crf=crf,
        preset=preset,
        fade=fade,
        zoom_start=zoom_start,
        zoom_delta=zoom_delta,
        output=output,
    )


def _min_int(value: object, label: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise CubePermanentError(f"{label} должен быть целым >= {minimum}")
    return value


def _optional_dimension(value: object, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value % 2:
        raise CubePermanentError(f"{label} должен быть чётным целым > 0")
    if not _MIN_SIZE <= value <= _MAX_SIZE:
        raise CubePermanentError(f"{label} должен быть в диапазоне 2..8192")
    return value


def _crf(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 51:
        raise CubePermanentError("config.crf должен быть целым в диапазоне 0..51")
    return value


def _preset(value: object) -> str:
    if not isinstance(value, str) or value not in _X264_PRESETS:
        raise CubePermanentError("config.preset недопустим для libx264")
    return value


def _number(
    value: object,
    label: str,
    *,
    minimum: float,
    strict: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise CubePermanentError(f"{label} должен быть числом")
    number = float(value)
    if not math.isfinite(number):
        raise CubePermanentError(f"{label} должен быть конечным числом")
    if number < minimum or (strict and number <= minimum):
        op = ">" if strict else ">="
        raise CubePermanentError(f"{label} должен быть числом {op} {minimum:g}")
    return number


def _media_path(item: CubeItem, context: CubeContext) -> Path:
    raw = item.inputs.get("media")
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise CubePermanentError("inputs.media обязателен и должен быть строкой")
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = context.work_dir / candidate
    if candidate.is_symlink():
        raise CubePermanentError("inputs.media не должен быть symlink")
    try:
        path = resolve_input_path(raw, context)
    except InputPathError as ex:
        raise CubePermanentError(str(ex)) from ex
    if path.is_symlink():
        raise CubePermanentError("inputs.media не должен быть symlink")
    if not path.is_file():
        raise _RetryInput("входной PNG не найден")
    return path


def _png_size(path: Path) -> tuple[int, int]:
    try:
        if path.stat().st_size <= 0:
            raise _RetryInput("входной PNG пуст")
        with Image.open(path) as image:
            if image.format != "PNG":
                raise CubePermanentError("inputs.media должен быть PNG")
            image.verify()
        with Image.open(path) as image:
            image.load()
            return image.size
    except CubePermanentError:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as ex:
        raise _RetryInput(f"не удалось прочитать PNG: {ex}") from ex


def _fmt(value: float) -> str:
    return f"{value:g}"


def _ffmpeg_command(
    media: Path,
    temp: Path,
    config: _VideoConfig,
    width: int,
    height: int,
    duration: float,
) -> list[str]:
    filters = (
        f"zoompan=z='{_fmt(config.zoom_start)}+{_fmt(config.zoom_delta)}*on/{config.frames}':"
        "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        f"d={config.frames}:s={width}x{height}:fps={config.fps},"
        f"fade=t=in:st=0:d={_fmt(config.fade)},format=yuv420p"
    )
    return [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(media),
        "-vf",
        filters,
        "-an",
        "-t",
        f"{duration:.3f}",
        "-r",
        str(config.fps),
        "-c:v",
        "libx264",
        "-preset",
        config.preset,
        "-crf",
        str(config.crf),
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(temp),
    ]


def _ffmpeg_failure(result: object) -> str | None:
    code = getattr(result, "returncode", None)
    if code == 0:
        return None
    stderr = getattr(result, "stderr", "") or ""
    tail = str(stderr).strip()[-_MAX_STDERR:]
    text = f"ffmpeg завершился с кодом {code}: {tail}"
    return text.strip() if code is not None else "ffmpeg не вернул код завершения"


def _allocate_temp(destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        dir=destination.parent,
        prefix=f".{destination.stem}.",
        suffix=".mp4",
    )
    with contextlib.suppress(OSError):
        os.close(fd)
    return Path(name)


class ProceduralVideoCube:
    """Local cube that encodes a silent procedural master MP4 from a PNG."""

    def __init__(
        self,
        *,
        ffmpeg: Callable[[list[str]], object] | None = None,
        timeout: float = 120.0,
    ) -> None:
        """Store optional ffmpeg port and subprocess timeout."""
        self._ffmpeg = ffmpeg
        self._timeout = timeout

    @property
    def passport(self) -> CubePassport:
        """Passport of the procedural_video cube."""
        return _PROCEDURAL_PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Validate config and encode one master MP4 per item."""
        validate_unique_items(items)
        parsed = _parse_config(config)
        return CubeResult(outcomes=tuple(self._video_item(item, parsed, context) for item in items))

    def _video_item(
        self,
        item: CubeItem,
        config: _VideoConfig,
        context: CubeContext,
    ) -> CubeOutcome:
        """Encode one item and map input or ffmpeg failures to retry."""
        relative = (
            config.output or f"video/{hashlib.sha256(item.key.encode()).hexdigest()[:16]}.mp4"
        )
        try:
            destination = resolve_work_destination(context.work_dir, relative)
        except _ArtifactError as ex:
            raise CubePermanentError(str(ex)) from ex
        duration = config.frames / config.fps
        try:
            media = _media_path(item, context)
            source_width, source_height = _png_size(media)
            width = config.width if config.width is not None else source_width
            height = config.height if config.height is not None else source_height
            _check_output_size(width, height)
        except _RetryInput as ex:
            return _outcome(item, CubeOutcomeStatus.RETRY, reason=str(ex))
        return self._encode_item(
            item, config, media, destination, relative, width, height, duration
        )

    def _encode_item(
        self,
        item: CubeItem,
        config: _VideoConfig,
        media: Path,
        destination: Path,
        relative: str,
        width: int,
        height: int,
        duration: float,
    ) -> CubeOutcome:
        """Run the single ffmpeg pass and atomically replace the output."""
        temp: Path | None = None
        moved = False
        try:
            temp = _allocate_temp(destination)
            command = _ffmpeg_command(media, temp, config, width, height, duration)
            failure = self._run_ffmpeg(command)
            if failure is not None:
                return _outcome(item, CubeOutcomeStatus.RETRY, reason=failure)
            if not temp.is_file() or temp.stat().st_size <= 0:
                return _outcome(
                    item,
                    CubeOutcomeStatus.RETRY,
                    reason="ffmpeg не создал выходной файл",
                )
            temp.chmod(_FILE_MODE)
            os.replace(temp, destination)  # noqa: PTH105 - контракт: os.replace
            moved = True
        except Exception as ex:  # noqa: BLE001 - write failures are retryable
            return _outcome(item, CubeOutcomeStatus.RETRY, reason=f"ошибка записи видео: {ex}")
        finally:
            if temp is not None and not moved:
                with contextlib.suppress(OSError):
                    temp.unlink(missing_ok=True)
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs={
                "media": str(destination),
                "path": relative,
                "width": width,
                "height": height,
                "fps": config.fps,
                "frames": config.frames,
                "duration": duration,
                "has_audio": False,
            },
        )

    def _run_ffmpeg(self, command: list[str]) -> str | None:
        """Run ffmpeg through the injected or default port."""
        try:
            if self._ffmpeg is not None:
                result = self._ffmpeg(command)
            else:
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=self._timeout,
                    check=False,
                )
        except Exception as ex:  # noqa: BLE001 - tool failure is retryable
            return f"ffmpeg недоступен или не ответил: {ex}"
        return _ffmpeg_failure(result)


def _check_output_size(width: int, height: int) -> None:
    """Require even, supported video dimensions."""
    for value in (width, height):
        if value % 2 or not _MIN_SIZE <= value <= _MAX_SIZE:
            raise CubePermanentError(
                f"размеры видео должны быть чётными в диапазоне 2..8192: {width}x{height}"
            )


__all__ = ["ProceduralVideoCube"]
