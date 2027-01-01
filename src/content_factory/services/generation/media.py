"""Metadata cleanup of downloaded video files.

The cleaner re-muxes a clip with ffmpeg instead of re-encoding it: every stream
is copied, container and stream metadata are dropped and the muxer writes no
service tags, so encoder and creation-time facts of the source no longer leak.
Frame rate, duration, frame size and codecs stay exactly as they were because
the streams are never decoded. The result replaces the file atomically; a
failed ffmpeg pass leaves the original file untouched.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import tempfile
from pathlib import Path

from content_factory.exceptions.generator import GeneratorError

_DEFAULT_TIMEOUT = 300.0
_FILE_MODE = 0o644
_MAX_STDERR = 400


def strip_metadata(path: Path, *, timeout: float = _DEFAULT_TIMEOUT) -> None:
    """Rewrite *path* without metadata, replacing the file atomically.

    Args:
        path: Video file whose metadata must be removed.
        timeout: Seconds before ffmpeg is killed.

    Raises:
        GeneratorError: The file is missing, ffmpeg is unavailable, hung or
            failed, or it produced no output. The original file is kept.
    """
    source = Path(path)
    if not source.is_file():
        raise GeneratorError(f"нет файла для очистки метаданных: {source}")
    temp: Path | None = None
    moved = False
    try:
        temp = _temp_path(source)
        _run(_ffmpeg_command(source, temp), timeout)
        if not temp.is_file() or temp.stat().st_size <= 0:
            raise GeneratorError(f"ffmpeg не создал выходной файл для {source}")
        temp.chmod(_FILE_MODE)
        os.replace(temp, source)  # noqa: PTH105 - контракт: os.replace
        moved = True
    finally:
        if temp is not None and not moved:
            with contextlib.suppress(OSError):
                temp.unlink(missing_ok=True)


def _ffmpeg_command(source: Path, target: Path) -> list[str]:
    """Return the stream-copy command that drops all metadata of *source*."""
    return [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(source),
        "-map",
        "0",
        "-c",
        "copy",
        "-dn",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        # bitexact keeps the mp4 muxer from writing its own encoder and
        # creation-time tags back into the cleaned file.
        "-fflags",
        "+bitexact",
        "-metadata",
        "encoder=",
        str(target),
    ]


def _temp_path(source: Path) -> Path:
    """Create an empty temp file next to *source* and return its path."""
    descriptor, name = tempfile.mkstemp(
        dir=source.parent,
        prefix=f".{source.stem}.",
        suffix=".mp4",
    )
    with contextlib.suppress(OSError):
        os.close(descriptor)
    return Path(name)


def _run(command: list[str], timeout: float) -> None:
    """Run one ffmpeg command, raising :class:`GeneratorError` on failure."""
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as ex:
        raise GeneratorError(f"{command[0]} не запустился или не ответил за {timeout:g} с") from ex
    if completed.returncode != 0:
        tail = completed.stderr.strip()[-_MAX_STDERR:]
        raise GeneratorError(f"{command[0]} завершился с кодом {completed.returncode}: {tail}")
