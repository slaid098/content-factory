"""Shared file, path and process helpers of the local media cubes."""

from __future__ import annotations

import contextlib
import json
import math
import os
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from content_factory.exceptions.cubes import (
    InputPathError,
    MediaReadError,
    ToolUnavailableError,
)
from content_factory.schemas.cubes.contract import CubeContext
from content_factory.schemas.cubes.media import VideoFacts

_FILE_MODE = 0o644
_DEFAULT_TIMEOUT = 60.0
MEDIA_INPUT_ARGS = (
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mp4,mov,webm,matroska",
)


def resolve_input_path(raw: object, context: CubeContext, *, label: str = "media") -> Path:
    """Resolve an item path and prove it stays inside work_dir or data_dir.

    Relative paths are resolved against ``work_dir``; symlinks are resolved
    before the containment check so an escape outside the allowed roots is
    rejected even when its lexical form looks safe.

    Raises:
        InputPathError: The path is absent, malformed or outside the roots.
    """
    if isinstance(raw, Path):
        candidate = raw
    elif isinstance(raw, str) and raw.strip():
        if "\x00" in raw:
            raise InputPathError(f"{label} содержит NUL")
        candidate = Path(raw)
    else:
        raise InputPathError(f"не задан путь к {label}")
    if not candidate.is_absolute():
        candidate = context.work_dir / candidate
    try:
        resolved = candidate.resolve(strict=False)
        roots = (
            context.work_dir.resolve(strict=False),
            context.data_dir.resolve(strict=False),
        )
    except (OSError, RuntimeError, ValueError) as ex:
        raise InputPathError(f"не удалось разрешить путь {label}: {ex}") from ex
    if not any(resolved.is_relative_to(root) for root in roots):
        raise InputPathError(f"путь {label} выходит за разрешённые каталоги")
    return resolved


def atomic_replace(
    destination: Path,
    writer: Callable[[Path], None],
    *,
    mode: int = _FILE_MODE,
    create_parents: bool = True,
) -> None:
    """Write through *writer* into a temp file and atomically replace *destination*.

    The temp file lives in the destination directory, so ``os.replace`` never
    crosses filesystems. A writer failure removes the temp file and leaves an
    existing destination intact.
    """
    if create_parents:
        destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        dir=destination.parent,
        prefix=f".{destination.name}.",
        suffix=".tmp",
    )
    temp_path = Path(temp_name)
    try:
        with contextlib.suppress(OSError):
            os.close(descriptor)
        writer(temp_path)
        temp_path.chmod(mode)
        os.replace(temp_path, destination)  # noqa: PTH105 - контракт: os.replace
    except BaseException:
        with contextlib.suppress(OSError):
            temp_path.unlink(missing_ok=True)
        raise


def probe_video(path: Path, *, timeout: float = _DEFAULT_TIMEOUT) -> VideoFacts:
    """Probe one video with ffprobe, separating tool failures from bad media.

    Raises:
        ToolUnavailableError: ffprobe is missing, cannot start or timed out.
        MediaReadError: ffprobe returned a non-zero status or invalid JSON.
    """
    command = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        *MEDIA_INPUT_ARGS,
        str(path),
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as ex:
        raise ToolUnavailableError("ffprobe недоступен или не ответил вовремя") from ex
    if completed.returncode != 0:
        raise MediaReadError("ffprobe не смог прочитать видео")
    try:
        payload: Any = json.loads(completed.stdout)
    except (TypeError, ValueError) as ex:
        raise MediaReadError("ffprobe вернул нечитаемый ответ") from ex
    if not isinstance(payload, dict):
        raise MediaReadError("ffprobe вернул не объект")
    streams = payload.get("streams")
    if not isinstance(streams, list):
        raise MediaReadError("ffprobe не вернул потоки видео")
    video = _first_probe_stream(streams, "video")
    has_audio = _first_probe_stream(streams, "audio") is not None
    if video is None:
        return VideoFacts(
            duration=_duration(payload, None),
            width=0,
            height=0,
            has_video=False,
            has_audio=has_audio,
        )
    duration = _duration(payload, video)
    width = _positive_int(video.get("width"))
    height = _positive_int(video.get("height"))
    if width is None or height is None:
        raise MediaReadError("ffprobe не вернул размеры видео")
    return VideoFacts(
        duration=duration,
        width=width,
        height=height,
        has_video=True,
        has_audio=has_audio,
        fps=_frame_rate(video),
    )


def normalize_probed(raw: object) -> VideoFacts:
    """Convert an injected probe result into :class:`VideoFacts`."""
    if isinstance(raw, VideoFacts):
        return raw
    if isinstance(raw, dict):
        duration = raw.get("duration")
        fps = raw.get("fps")
        return VideoFacts(
            duration=None if duration is None else float(duration),
            width=int(raw.get("width") or 0),
            height=int(raw.get("height") or 0),
            has_video=bool(raw.get("has_video", True)),
            has_audio=bool(raw.get("has_audio", False)),
            fps=None if fps is None else float(fps),
        )
    duration = getattr(raw, "duration", None)
    fps = getattr(raw, "fps", None)
    return VideoFacts(
        duration=None if duration is None else float(duration),
        width=int(getattr(raw, "width", 0) or 0),
        height=int(getattr(raw, "height", 0) or 0),
        has_video=bool(getattr(raw, "has_video", True)),
        has_audio=bool(getattr(raw, "has_audio", False)),
        fps=None if fps is None else float(fps),
    )


def _first_probe_stream(streams: list[Any], kind: str) -> dict[str, Any] | None:
    """Return the first stream of the requested codec type."""
    return next(
        (
            stream
            for stream in streams
            if isinstance(stream, dict) and stream.get("codec_type") == kind
        ),
        None,
    )


def _positive_int(raw: object) -> int | None:
    """Parse a positive integer ffprobe scalar."""
    if isinstance(raw, bool) or raw is None:
        return None
    if not isinstance(raw, int | str):
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def _frame_rate(stream: dict[str, Any]) -> float | None:
    """Read the first positive frame rate reported by ffprobe."""
    for key in ("r_frame_rate", "avg_frame_rate"):
        value = _parse_rate(stream.get(key))
        if value is not None:
            return value
    return None


def _parse_rate(raw: object) -> float | None:
    """Parse a rational or plain ffprobe frame rate."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int | float):
        value = float(raw)
    elif isinstance(raw, str):
        numerator, _, denominator = raw.strip().partition("/")
        try:
            value = float(numerator)
            if denominator:
                divisor = float(denominator)
                if divisor == 0:
                    return None
                value /= divisor
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value


def _duration(payload: dict[str, Any], video: dict[str, Any] | None) -> float | None:
    """Read a positive finite duration from format or video stream data."""
    candidates: list[Any] = []
    container = payload.get("format")
    if isinstance(container, dict):
        candidates.append(container.get("duration"))
    if video is not None:
        candidates.append(video.get("duration"))
    for raw in candidates:
        if isinstance(raw, bool) or raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = None
        if value is not None and math.isfinite(value) and value > 0:
            return value
    return None


__all__ = [
    "MEDIA_INPUT_ARGS",
    "InputPathError",
    "MediaReadError",
    "ToolUnavailableError",
    "VideoFacts",
    "atomic_replace",
    "normalize_probed",
    "probe_video",
    "resolve_input_path",
]
