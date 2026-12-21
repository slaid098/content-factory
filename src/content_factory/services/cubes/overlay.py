"""Local overlay cube: applies a data-driven style to an image or video."""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import tempfile
import warnings
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from PIL import Image, ImageFont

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
from content_factory.schemas.cubes.overlay import (
    OverlayCubeConfig,
    OverlayStyle,
)
from content_factory.services.cubes._local import (
    MEDIA_INPUT_ARGS,
    InputPathError,
    MediaReadError,
    ToolUnavailableError,
    VideoFacts,
    atomic_replace,
    normalize_probed,
    resolve_input_path,
)
from content_factory.services.cubes._local import (
    probe_video as _default_probe_video,
)
from content_factory.services.cubes._overlay_render import (
    StyleError,
    parse_style,
    render_layer,
)
from content_factory.services.cubes._shared import (
    _ArtifactError,
    resolve_destination,
    validate_destination,
)
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.validation import validate_unique_items

_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg"})
_VIDEO_SUFFIXES = frozenset({".mp4", ".mov", ".webm", ".mkv"})
_OUTPUT_VIDEO_SUFFIXES = frozenset({".mp4"})
_OUTPUT_SUFFIXES = _IMAGE_SUFFIXES | _OUTPUT_VIDEO_SUFFIXES
_SYSTEM_FONT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_CONFIG_KEYS = frozenset({"output", "style", "audio_input"})
_FILE_MODE = 0o644
_MAX_STDERR = 400
_AUDIO_INPUT_ARGS = (
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mp4,m4a,mov,mp3,aac,wav,ogg,flac,opus,matroska,webm",
)


def _parse_config(
    config: Mapping[str, Any], context: CubeContext
) -> tuple[OverlayCubeConfig, Path]:
    """Validate the top-level overlay config and its output destination."""
    if not isinstance(config, Mapping):
        raise CubePermanentError("config кубика overlay должен быть словарём")
    unknown = sorted(str(key) for key in config if key not in _CONFIG_KEYS)
    if unknown:
        raise CubePermanentError(f"config кубика overlay: неизвестные ключи {', '.join(unknown)}")
    raw_output = config.get("output")
    try:
        relative = validate_destination(raw_output)
        output_path = resolve_destination(context.work_dir, relative)
    except _ArtifactError as ex:
        raise CubePermanentError(f"config.output: {ex}") from ex
    if output_path.suffix.lower() not in _OUTPUT_SUFFIXES:
        raise CubePermanentError("config.output должен иметь расширение png, jpg, jpeg или mp4")
    style = config.get("style")
    if not isinstance(style, Mapping):
        raise CubePermanentError("config.style кубика overlay должен быть словарём")
    audio_input = config.get("audio_input")
    if audio_input is not None and (
        not isinstance(audio_input, str) or not audio_input.strip() or "\x00" in audio_input
    ):
        raise CubePermanentError("config.audio_input должен быть непустой строкой")
    return (
        OverlayCubeConfig(
            output=relative,
            style=style,
            audio_input=audio_input.strip() if isinstance(audio_input, str) else None,
        ),
        output_path,
    )


def _load_font(source: str | Path, size: float) -> ImageFont.FreeTypeFont:
    """Load a font by path or system name; tests replace this seam."""
    try:
        return ImageFont.truetype(str(source), max(1, int(round(size))))
    except (OSError, ValueError) as ex:
        raise StyleError(f"не удалось открыть шрифт {source}") from ex


def _font_candidate(root: Path, raw: str) -> Path | None:
    """Resolve a relative font name under one root, or ``None`` when unsafe."""
    try:
        candidate = (root / raw).resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None
    return candidate if candidate.is_relative_to(root) else None


def _font_source(raw: str, context: CubeContext) -> str | Path:
    """Resolve a font path inside allowed roots or a safe system font name."""
    if "\x00" in raw or not raw.strip():
        raise StyleError("некорректное имя шрифта")
    roots = (
        context.work_dir.resolve(strict=False),
        context.data_dir.resolve(strict=False),
    )
    is_path = "/" in raw or "\\" in raw or Path(raw).is_absolute()
    if not is_path:
        for root in roots:
            candidate = _font_candidate(root, raw)
            if candidate is not None and candidate.is_file():
                return candidate
        if not _SYSTEM_FONT_RE.fullmatch(raw) or raw in {".", ".."}:
            raise StyleError(f"небезопасное имя системного шрифта {raw!r}")
        return raw
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = context.work_dir / candidate
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as ex:
        raise StyleError(f"не удалось разрешить шрифт {raw!r}: {ex}") from ex
    if not any(resolved.is_relative_to(root) for root in roots):
        raise StyleError("шрифт находится вне разрешённых каталогов")
    if not resolved.is_file():
        raise StyleError(f"шрифт не найден: {raw}")
    return resolved


def _call_probe(probe: object, path: Path, timeout: float) -> object:
    """Call a callable or object probe port with an optional timeout."""
    method = getattr(probe, "probe", probe)
    if not callable(method):
        raise ToolUnavailableError("порт ffprobe не является вызываемым")
    try:
        return method(path, timeout=timeout)
    except TypeError as ex:
        if "timeout" not in str(ex):
            raise
        return method(path)


def _probe_media(path: Path, timeout: float) -> object:
    """Default ffprobe seam replaced in tests."""
    return _default_probe_video(path, timeout=timeout)


def _probe_result(facts: VideoFacts) -> str | None:
    """Return a failure reason when probed facts cannot be overlaid."""
    if not facts.has_video:
        return "в файле нет видеопотока"
    if facts.width <= 0 or facts.height <= 0:
        return "не удалось определить размеры видео"
    limit = Image.MAX_IMAGE_PIXELS
    if limit is not None and facts.width * facts.height > limit:
        return "слишком большое разрешение видео"
    return None


def _ffmpeg_command(
    source: Path,
    layer: Path,
    output: Path,
    audio: Path | None,
    *,
    source_audio: bool,
) -> list[str]:
    """Build the ffmpeg command for a video overlay with audio policy."""
    command = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        *MEDIA_INPUT_ARGS,
        "-i",
        str(source),
        "-protocol_whitelist",
        "file",
        "-i",
        str(layer),
    ]
    if audio is not None:
        command += [*_AUDIO_INPUT_ARGS, "-stream_loop", "-1", "-i", str(audio)]
    command += [
        "-filter_complex",
        "[0:v][1:v]overlay=0:0:format=auto,format=yuv420p[v]",
        "-map",
        "[v]",
    ]
    if audio is not None:
        command += ["-map", "2:a", "-c:a", "aac", "-b:a", "128k", "-shortest"]
    elif source_audio:
        command += ["-map", "0:a?", "-c:a", "aac", "-b:a", "128k"]
    else:
        command += ["-an"]
    command += [
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "18",
        "-movflags",
        "+faststart",
        str(output),
    ]
    return command


def _ffmpeg_failed(result: object) -> str | None:
    """Return a retry reason when an ffmpeg result reports failure."""
    code = getattr(result, "returncode", result)
    if code is None:
        return None
    if isinstance(code, bool) or not isinstance(code, int):
        return None
    if code != 0:
        tail = str(getattr(result, "stderr", "") or "").strip()[-_MAX_STDERR:]
        return f"ffmpeg завершился с кодом {code}: {tail}".strip()
    return None


def _close_fd(descriptor: int | None) -> None:
    """Close one temporary file descriptor, ignoring close errors."""
    if descriptor is not None:
        with contextlib.suppress(OSError):
            os.close(descriptor)


def _create_video_temps(output_path: Path) -> tuple[Path, Path]:
    """Create layer and output temp files, removing a half-created pair."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    layer_fd: int | None = None
    output_fd: int | None = None
    layer_path: Path | None = None
    temp_output: Path | None = None
    try:
        layer_fd, layer_name = tempfile.mkstemp(
            dir=output_path.parent, prefix=f".{output_path.stem}.", suffix=".layer.png"
        )
        layer_path = Path(layer_name)
        output_fd, output_name = tempfile.mkstemp(
            dir=output_path.parent, prefix=f".{output_path.stem}.", suffix=output_path.suffix
        )
        temp_output = Path(output_name)
        return layer_path, temp_output
    except BaseException:
        if layer_path is not None:
            with contextlib.suppress(OSError):
                layer_path.unlink(missing_ok=True)
        raise
    finally:
        _close_fd(layer_fd)
        _close_fd(output_fd)


_PASSPORT = CubePassport(
    name="overlay",
    work_type=WorkType.LOCAL,
    description="Наложение стиля из данных на изображение или видео через PIL и ffmpeg.",
)


class OverlayCube:
    """Local image/video overlay cube with injectable tool ports."""

    def __init__(
        self,
        *,
        probe: object | None = None,
        ffmpeg: Callable[[list[str]], object] | None = None,
        font_loader: Callable[[str | Path, float], Any] | None = None,
        timeout: float = 120.0,
    ) -> None:
        """Store optional probe, ffmpeg and font-loader ports."""
        self._probe = probe if probe is not None else _probe_media
        self._ffmpeg = ffmpeg
        self._font_loader = font_loader or _load_font
        self._timeout = timeout

    @property
    def passport(self) -> CubePassport:
        """Passport of the local overlay cube."""
        return _PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Validate config and style, then process every media item."""
        validate_unique_items(items)
        parsed, output_path = _parse_config(config, context)
        try:
            style = parse_style(parsed.style)
        except StyleError as ex:
            reason = str(ex)
            return CubeResult(
                outcomes=tuple(
                    _outcome(item, CubeOutcomeStatus.FAILED, reason=reason) for item in items
                )
            )
        outcomes = [self._overlay_item(item, parsed, style, output_path, context) for item in items]
        return CubeResult(outcomes=tuple(outcomes))

    def _overlay_item(
        self,
        item: CubeItem,
        config: OverlayCubeConfig,
        style: OverlayStyle,
        output_path: Path,
        context: CubeContext,
    ) -> CubeOutcome:
        """Overlay one item and map failures to cube outcomes."""
        try:
            media = resolve_input_path(item.inputs.get("media"), context)
        except InputPathError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
        if not media.is_file():
            return _outcome(item, CubeOutcomeStatus.FAILED, reason="файл медиа не найден")
        suffix = media.suffix.lower()
        if suffix in _IMAGE_SUFFIXES:
            return self._overlay_image(item, media, config, style, output_path, context)
        if suffix in _VIDEO_SUFFIXES:
            return self._overlay_video(item, media, config, style, output_path, context)
        return _outcome(item, CubeOutcomeStatus.FAILED, reason="неподдерживаемый тип медиа")

    def _values(self, item: CubeItem, context: CubeContext) -> dict[str, Any] | None:
        """Build template values from item inputs, texts and values."""
        values: dict[str, Any] = {}
        for key, raw in item.inputs.items():
            if key == "media":
                continue
            values[key] = raw
        for section in ("texts", "values"):
            raw = item.inputs.get(section)
            if raw is None:
                continue
            if not isinstance(raw, Mapping):
                return None
            values.update(raw)
        for raw_value in values.values():
            if isinstance(raw_value, Path):
                values = {
                    key: str(val) if isinstance(val, Path) else val for key, val in values.items()
                }
                break
        return values

    def _font_for(
        self,
        context: CubeContext,
    ) -> Callable[[str, float], ImageFont.FreeTypeFont | ImageFont.ImageFont]:
        """Build a cached font loader bound to the allowed roots."""

        cache: dict[tuple[str, int], Any] = {}

        def load(raw: str, size: float) -> Any:
            key = (raw, int(round(size)))
            if key in cache:
                return cache[key]
            try:
                source = _font_source(raw, context)
                font = self._font_loader(source, size)
            except OSError as ex:
                raise StyleError(f"не удалось открыть шрифт {raw}") from ex
            cache[key] = font
            return font

        return load

    def _audio_path(
        self,
        item: CubeItem,
        config: OverlayCubeConfig,
        context: CubeContext,
    ) -> tuple[Path | None, bool]:
        """Resolve the optional external audio input, reporting presence."""
        if config.audio_input is None:
            return None, False
        raw = item.inputs.get(config.audio_input)
        if raw is None or raw == "":
            return None, False
        path = resolve_input_path(raw, context, label="аудио")
        if not path.is_file():
            raise InputPathError(f"аудиодорожка не найдена: {raw}")
        return path, True

    def _overlay_image(
        self,
        item: CubeItem,
        media: Path,
        config: OverlayCubeConfig,
        style: OverlayStyle,
        output_path: Path,
        context: CubeContext,
    ) -> CubeOutcome:
        """Overlay a PIL layer on an image and save by output extension."""
        if output_path.suffix.lower() not in _IMAGE_SUFFIXES:
            return _outcome(
                item,
                CubeOutcomeStatus.FAILED,
                reason="для изображения output должен быть PNG или JPEG",
            )
        try:
            _, has_audio = self._audio_path(item, config, context)
        except InputPathError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
        if has_audio:
            return _outcome(
                item,
                CubeOutcomeStatus.FAILED,
                reason="внешняя аудиодорожка допустима только для видео",
            )
        values = self._values(item, context)
        if values is None:
            return _outcome(
                item, CubeOutcomeStatus.FAILED, reason="texts и values должны быть словарями"
            )
        return self._render_image(item, media, output_path, style, values, context)

    def _render_image(
        self,
        item: CubeItem,
        media: Path,
        output_path: Path,
        style: OverlayStyle,
        values: Mapping[str, Any],
        context: CubeContext,
    ) -> CubeOutcome:
        """Draw the style layer over a decoded image and replace the output."""
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(media) as source:
                    if source.format not in {"PNG", "JPEG"}:
                        return _outcome(
                            item,
                            CubeOutcomeStatus.FAILED,
                            reason=f"неподдерживаемый формат изображения: {source.format}",
                        )
                    source.load()
                    size = source.size
                    base = source.convert("RGBA")
            layer = render_layer(size[0], size[1], style, values, self._font_for(context))
            combined = Image.alpha_composite(base, layer)
            image_format = "PNG" if output_path.suffix.lower() == ".png" else "JPEG"
            if image_format == "JPEG":
                combined = combined.convert("RGB")
            atomic_replace(
                output_path,
                lambda temp: combined.save(temp, format=image_format),
                mode=_FILE_MODE,
            )
        except (Image.DecompressionBombError, Image.DecompressionBombWarning):
            return _outcome(item, CubeOutcomeStatus.FAILED, reason="слишком большое изображение")
        except StyleError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
        except (OSError, ValueError) as ex:
            return _outcome(
                item, CubeOutcomeStatus.FAILED, reason=f"ошибка обработки изображения: {ex}"
            )
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs={"media": str(output_path), "kind": "image"},
        )

    def _overlay_video(
        self,
        item: CubeItem,
        media: Path,
        config: OverlayCubeConfig,
        style: OverlayStyle,
        output_path: Path,
        context: CubeContext,
    ) -> CubeOutcome:
        """Probe a video, render a layer and composite it through ffmpeg."""
        if output_path.suffix.lower() not in _OUTPUT_VIDEO_SUFFIXES:
            return _outcome(
                item,
                CubeOutcomeStatus.FAILED,
                reason="для видео output должен быть файлом .mp4",
            )
        values = self._values(item, context)
        if values is None:
            return _outcome(
                item, CubeOutcomeStatus.FAILED, reason="texts и values должны быть словарями"
            )
        try:
            audio, has_external = self._audio_path(item, config, context)
        except InputPathError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
        facts, failure = self._probe_item(item, media)
        if failure is not None or facts is None:
            return failure or _outcome(
                item, CubeOutcomeStatus.FAILED, reason="не удалось прочитать видео"
            )
        problem = _probe_result(facts)
        if problem is not None:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=problem)
        try:
            return self._composite_video(
                item,
                media,
                output_path,
                style,
                values,
                context,
                facts,
                audio if has_external else None,
            )
        except StyleError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))

    def _probe_item(
        self,
        item: CubeItem,
        media: Path,
    ) -> tuple[VideoFacts | None, CubeOutcome | None]:
        """Probe the video and map tool/media errors to outcomes."""
        try:
            raw = _call_probe(self._probe, media, self._timeout)
        except (ToolUnavailableError, TimeoutError, subprocess.TimeoutExpired) as ex:
            return None, _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=str(ex) or "ffprobe недоступен",
            )
        except MediaReadError as ex:
            return None, _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
        except PermissionError as ex:
            return None, _outcome(
                item, CubeOutcomeStatus.FAILED, reason=f"нет доступа к видео: {ex}"
            )
        except OSError as ex:
            return None, _outcome(item, CubeOutcomeStatus.RETRY, reason=f"ffprobe недоступен: {ex}")
        if raw is None:
            return None, _outcome(
                item, CubeOutcomeStatus.FAILED, reason="не удалось прочитать видео"
            )
        try:
            return normalize_probed(raw), None
        except (TypeError, ValueError) as ex:
            return None, _outcome(
                item, CubeOutcomeStatus.FAILED, reason=f"некорректные данные ffprobe: {ex}"
            )

    def _composite_video(
        self,
        item: CubeItem,
        media: Path,
        output_path: Path,
        style: OverlayStyle,
        values: Mapping[str, Any],
        context: CubeContext,
        facts: VideoFacts,
        audio: Path | None,
    ) -> CubeOutcome:
        """Render the layer, run ffmpeg and atomically replace the output."""
        layer_path: Path | None = None
        temp_output: Path | None = None
        moved = False
        try:
            layer_path, temp_output = _create_video_temps(output_path)
            layer = render_layer(facts.width, facts.height, style, values, self._font_for(context))
            layer.save(layer_path, format="PNG")
            command = _ffmpeg_command(
                media,
                layer_path,
                temp_output,
                audio,
                source_audio=facts.has_audio,
            )
            failure = self._run_ffmpeg(item, command)
            if failure is not None:
                return failure
            if not temp_output.is_file() or temp_output.stat().st_size == 0:
                return _outcome(
                    item,
                    CubeOutcomeStatus.RETRY,
                    reason="ffmpeg не создал выходной файл",
                )
            temp_output.chmod(_FILE_MODE)
            os.replace(temp_output, output_path)  # noqa: PTH105 - контракт: os.replace
            moved = True
        except OSError as ex:
            return _outcome(
                item,
                CubeOutcomeStatus.FAILED,
                reason=f"ошибка записи видео: {ex}",
            )
        finally:
            if layer_path is not None:
                with contextlib.suppress(OSError):
                    layer_path.unlink(missing_ok=True)
            if temp_output is not None and not moved:
                with contextlib.suppress(OSError):
                    temp_output.unlink(missing_ok=True)
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs={
                "media": str(output_path),
                "kind": "video",
                "has_audio": True if audio is not None else facts.has_audio,
            },
        )

    def _run_ffmpeg(
        self,
        item: CubeItem,
        command: list[str],
    ) -> CubeOutcome | None:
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
        except (OSError, subprocess.TimeoutExpired) as ex:
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=f"ffmpeg недоступен или не ответил: {ex}",
            )
        reason = _ffmpeg_failed(result)
        if reason is not None:
            return _outcome(item, CubeOutcomeStatus.RETRY, reason=reason)
        return None


__all__ = ["OverlayCube"]
