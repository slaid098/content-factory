"""Local overlay cube: applies a data-driven style to an image or video."""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import tempfile
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageFont, ImageOps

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
    LegacyCardStyle,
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
    parse_legacy_card,
    parse_style,
    render_layer,
    render_legacy_card,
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
_CONFIG_KEYS = frozenset({"output", "style", "audio_input", "format", "audio"})
_FILE_MODE = 0o644
_DEFAULT_CRF = 18
_DEFAULT_PRESET = "fast"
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
    if style is not None and not isinstance(style, Mapping):
        raise CubePermanentError("config.style кубика overlay должен быть словарём")
    audio_input = config.get("audio_input")
    if audio_input is not None and (
        not isinstance(audio_input, str) or not audio_input.strip() or "\x00" in audio_input
    ):
        raise CubePermanentError("config.audio_input должен быть непустой строкой")
    format_spec = config.get("format")
    if format_spec is not None and not isinstance(format_spec, Mapping):
        raise CubePermanentError("config.format должен быть словарём")
    audio_spec = config.get("audio")
    if audio_spec is not None and not isinstance(audio_spec, Mapping):
        raise CubePermanentError("config.audio должен быть словарём")
    return (
        OverlayCubeConfig(
            output=relative,
            style=dict(style) if isinstance(style, Mapping) else None,
            audio_input=audio_input.strip() if isinstance(audio_input, str) else None,
            format=dict(format_spec) if isinstance(format_spec, Mapping) else None,
            audio=dict(audio_spec) if isinstance(audio_spec, Mapping) else None,
        ),
        output_path,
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
_FORMAT_KEYS = frozenset({"width", "height", "crop", "fps", "start", "duration", "crf", "preset"})
_AUDIO_KEYS = frozenset({"mode", "volume", "fade_in", "loop", "codec", "bitrate"})
_AUDIO_MODES = frozenset({"music", "keep", "silent"})


@dataclass(frozen=True, slots=True)
class _FormatSpec:
    """Validated format/trim settings for the final ffmpeg pass."""

    width: int | None = None
    height: int | None = None
    crop: str = "crop"
    fps: float | None = None
    start: float = 0.0
    duration: float | None = None
    crf: int = _DEFAULT_CRF
    preset: str = _DEFAULT_PRESET


@dataclass(frozen=True, slots=True)
class _AudioSpec:
    """Validated audio mix settings for the final ffmpeg pass."""

    mode: str = "silent"
    volume: float = 0.35
    fade_in: float = 0.5
    loop: bool = True
    codec: str = "aac"
    bitrate: str = "128k"


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CubePermanentError(f"config.format.{name} должен быть целым числом > 0")
    return value


def _positive_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise CubePermanentError(f"config.format.{name} должен быть числом > 0")
    return float(value)


def _non_negative_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise CubePermanentError(f"{name} должен быть числом >= 0")
    return float(value)


def _parse_format(raw: Mapping[str, Any] | None) -> _FormatSpec:
    """Validate the optional ``format`` mapping."""
    if raw is None:
        return _FormatSpec()
    unknown = sorted(str(key) for key in raw if key not in _FORMAT_KEYS)
    if unknown:
        raise CubePermanentError(f"config.format: неизвестные ключи {', '.join(unknown)}")
    width = _positive_int(raw["width"], "width") if raw.get("width") is not None else None
    height = _positive_int(raw["height"], "height") if raw.get("height") is not None else None
    crop = raw.get("crop", "crop")
    if not isinstance(crop, str) or crop not in {"crop", "pad"}:
        raise CubePermanentError("config.format.crop должен быть 'crop' или 'pad'")
    fps = _positive_number(raw["fps"], "fps") if raw.get("fps") is not None else None
    start = _non_negative_number(raw.get("start", 0.0), "config.format.start")
    duration = (
        _positive_number(raw["duration"], "duration") if raw.get("duration") is not None else None
    )
    crf_raw = raw.get("crf", _DEFAULT_CRF)
    if isinstance(crf_raw, bool) or not isinstance(crf_raw, int) or not 0 <= crf_raw <= 51:
        raise CubePermanentError("config.format.crf должен быть целым числом 0..51")
    preset = raw.get("preset", _DEFAULT_PRESET)
    if not isinstance(preset, str) or preset not in _X264_PRESETS:
        raise CubePermanentError("config.format.preset недопустим для libx264")
    return _FormatSpec(
        width=width,
        height=height,
        crop=str(crop),
        fps=fps,
        start=start,
        duration=duration,
        crf=crf_raw,
        preset=preset,
    )


def _parse_audio(raw: Mapping[str, Any] | None) -> _AudioSpec | None:
    """Validate the optional ``audio`` mapping."""
    if raw is None:
        return None
    unknown = sorted(str(key) for key in raw if key not in _AUDIO_KEYS)
    if unknown:
        raise CubePermanentError(f"config.audio: неизвестные ключи {', '.join(unknown)}")
    mode = raw.get("mode")
    if not isinstance(mode, str) or mode not in _AUDIO_MODES:
        raise CubePermanentError("config.audio.mode должен быть music, keep или silent")
    volume = _non_negative_number(raw.get("volume", 0.35), "config.audio.volume")
    fade_in = _non_negative_number(raw.get("fade_in", 0.5), "config.audio.fade_in")
    loop = raw.get("loop", True)
    if not isinstance(loop, bool):
        raise CubePermanentError("config.audio.loop должен быть bool")
    codec = raw.get("codec", "aac")
    if codec != "aac":
        raise CubePermanentError("config.audio.codec поддерживает только aac")
    bitrate = raw.get("bitrate", "128k")
    if not isinstance(bitrate, str) or not bitrate.strip():
        raise CubePermanentError("config.audio.bitrate должен быть непустой строкой")
    return _AudioSpec(
        mode=str(mode),
        volume=volume,
        fade_in=fade_in,
        loop=loop,
        codec="aac",
        bitrate=bitrate.strip(),
    )


def _legacy_blocks(values: Mapping[str, Any]) -> list[tuple[str, ...]]:
    """Extract legacy card text blocks from cube template values."""
    raw = values.get("blocks")
    if isinstance(raw, str) and raw.strip():
        return [tuple(raw.splitlines())]
    if isinstance(raw, (list, tuple)):
        blocks: list[tuple[str, ...]] = []
        for entry in raw:
            if isinstance(entry, str) and entry.strip():
                blocks.append(tuple(entry.splitlines()))
            elif isinstance(entry, (list, tuple)):
                lines = tuple(str(line) for line in entry if str(line).strip())
                if lines:
                    blocks.append(lines)
        return blocks
    blocks = []
    if "block1" in values or "block2" in values:
        for key in ("block1", "block2"):
            entry = values.get(key)
            if isinstance(entry, str) and entry.strip():
                blocks.append(tuple(entry.splitlines()))
        return blocks
    for key in ("text", "title", "body", "caption"):
        entry = values.get(key)
        if isinstance(entry, str) and entry.strip():
            blocks.append(tuple(entry.splitlines()))
    if blocks:
        return blocks
    for entry in values.values():
        if isinstance(entry, str) and entry.strip():
            blocks.append(tuple(entry.splitlines()))
    return blocks[:2]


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


def _target_size_values(
    format_spec: _FormatSpec,
    source_width: int,
    source_height: int,
) -> tuple[int | None, int | None]:
    """Resolve configured dimensions, preserving aspect for one missing side."""
    width, height = format_spec.width, format_spec.height
    if width is not None and height is not None:
        return width, height
    if source_width <= 0 or source_height <= 0:
        return width, height
    if width is not None:
        scaled = round(width * source_height / source_width / 2) * 2
        return width, max(2, scaled)
    if height is not None:
        scaled = round(height * source_width / source_height / 2) * 2
        return max(2, scaled), height
    return None, None


def _target_size(
    format_spec: _FormatSpec,
    facts: VideoFacts | None,
) -> tuple[int | None, int | None]:
    """Resolve configured dimensions from probed video facts."""
    if facts is None:
        return format_spec.width, format_spec.height
    return _target_size_values(format_spec, facts.width, facts.height)


def _image_target_size(
    format_spec: _FormatSpec,
    size: tuple[int, int],
) -> tuple[int | None, int | None]:
    """Resolve configured dimensions from image dimensions."""
    return _target_size_values(format_spec, size[0], size[1])


def _video_filters(
    layer: Path | None,
    format_spec: _FormatSpec,
    facts: VideoFacts | None,
) -> str:
    """Build the filter chain for overlay, trim, fps and size in one pass."""
    chain = ["[0:v][1:v]overlay=0:0:format=auto"] if layer is not None else ["[0:v]null"]
    trim: list[str] = []
    if format_spec.start > 0:
        trim.append(f"start={format_spec.start:g}")
    if format_spec.duration is not None:
        trim.append(f"duration={format_spec.duration:g}")
    if trim:
        chain.append(f"trim={':'.join(trim)},setpts=PTS-STARTPTS")
    if format_spec.fps is not None:
        chain.append(f"fps={format_spec.fps:g}")
    width, height = _target_size(format_spec, facts)
    if width is not None and height is not None:
        if format_spec.crop == "pad":
            chain.append(
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black"
            )
        else:
            chain.append(
                f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"
            )
    chain.append("format=yuv420p")
    return ",".join(chain) + "[v]"


def _ffmpeg_command(
    source: Path,
    layer: Path | None,
    output: Path,
    audio: Path | None,
    *,
    source_audio: bool,
    format_spec: _FormatSpec | None = None,
    audio_spec: _AudioSpec | None = None,
    facts: VideoFacts | None = None,
) -> list[str]:
    """Build the single-pass ffmpeg command for video, overlay, format and audio."""
    spec = format_spec or _FormatSpec()
    if audio_spec is not None:
        mode = audio_spec.mode
    elif audio is not None:
        mode = "music"
    elif source_audio:
        mode = "keep"
    else:
        mode = "silent"
    if mode == "keep" and not source_audio:
        mode = "silent"
    if mode == "music" and audio is None:
        raise CubePermanentError("config.audio.mode=music требует audio_input")
    command = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        *MEDIA_INPUT_ARGS,
        "-i",
        str(source),
    ]
    if layer is not None:
        command += ["-protocol_whitelist", "file", "-i", str(layer)]
    audio_index: int | None = None
    if mode == "music" and audio is not None:
        audio_index = 2 if layer is not None else 1
        command += [*_AUDIO_INPUT_ARGS]
        if audio_spec is None or audio_spec.loop:
            command += ["-stream_loop", "-1"]
        command += ["-i", str(audio)]
    command += [
        "-filter_complex",
        _video_filters(layer, spec, facts),
        "-map",
        "[v]",
    ]
    if mode == "music" and audio_index is not None:
        mix = audio_spec or _AudioSpec(mode="music")
        command += [
            "-map",
            f"{audio_index}:a",
            "-af",
            f"volume={mix.volume:g},afade=t=in:st=0:d={mix.fade_in:g}",
            "-c:a",
            mix.codec,
            "-b:a",
            mix.bitrate,
            "-shortest",
        ]
    elif mode == "keep":
        bitrate = audio_spec.bitrate if audio_spec is not None else "128k"
        codec = audio_spec.codec if audio_spec is not None else "aac"
        command += ["-map", "0:a?", "-c:a", codec, "-b:a", bitrate]
        keep_trim: list[str] = []
        if spec.start > 0:
            keep_trim.append(f"start={spec.start:g}")
        if spec.duration is not None:
            keep_trim.append(f"duration={spec.duration:g}")
        if keep_trim:
            command += [
                "-af",
                f"atrim={':'.join(keep_trim)},asetpts=PTS-STARTPTS",
            ]
    else:
        command += ["-an"]
    command += [
        "-c:v",
        "libx264",
        "-preset",
        spec.preset,
        "-crf",
        str(spec.crf),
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
        format_spec = _parse_format(parsed.format)
        audio_spec = _parse_audio(parsed.audio)
        if audio_spec is not None and audio_spec.mode == "music" and parsed.audio_input is None:
            raise CubePermanentError("config.audio.mode=music требует audio_input")
        if audio_spec is not None and output_path.suffix.lower() in _IMAGE_SUFFIXES:
            raise CubePermanentError("config.audio допустим только для видео")
        raw_style = parsed.style if parsed.style else None
        try:
            style = parse_style(raw_style) if raw_style is not None else None
            legacy = parse_legacy_card(raw_style) if raw_style is not None else None
        except StyleError as ex:
            reason = str(ex)
            return CubeResult(
                outcomes=tuple(
                    _outcome(item, CubeOutcomeStatus.FAILED, reason=reason) for item in items
                )
            )
        style_font = ""
        if raw_style is not None and isinstance(raw_style.get("font"), str):
            style_font = str(raw_style["font"])
        if not style_font and legacy is not None:
            style_font = "DejaVuSans.ttf"
        outcomes = [
            self._overlay_item(
                item,
                parsed,
                style,
                legacy,
                style_font,
                format_spec,
                audio_spec,
                output_path,
                context,
            )
            for item in items
        ]
        return CubeResult(outcomes=tuple(outcomes))

    def _overlay_item(
        self,
        item: CubeItem,
        config: OverlayCubeConfig,
        style: OverlayStyle | None,
        legacy: LegacyCardStyle | None,
        style_font: str,
        format_spec: _FormatSpec,
        audio_spec: _AudioSpec | None,
        output_path: Path,
        context: CubeContext,
    ) -> CubeOutcome:
        """Overlay one item and map failures to cube outcomes."""
        try:
            media = resolve_input_path(item.inputs.get("media"), context)
        except InputPathError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
        if not media.is_file():
            return _outcome(item, CubeOutcomeStatus.RETRY, reason="файл медиа не найден")
        suffix = media.suffix.lower()
        if suffix in _IMAGE_SUFFIXES:
            return self._overlay_image(
                item,
                media,
                config,
                style,
                legacy,
                style_font,
                format_spec,
                output_path,
                context,
            )
        if suffix in _VIDEO_SUFFIXES:
            return self._overlay_video(
                item,
                media,
                config,
                style,
                legacy,
                style_font,
                format_spec,
                audio_spec,
                output_path,
                context,
            )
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
        style: OverlayStyle | None,
        legacy: LegacyCardStyle | None,
        style_font: str,
        format_spec: _FormatSpec,
        output_path: Path,
        context: CubeContext,
    ) -> CubeOutcome:
        """Overlay an optional PIL layer on an image and save by output extension."""
        if output_path.suffix.lower() not in _IMAGE_SUFFIXES:
            return _outcome(
                item,
                CubeOutcomeStatus.FAILED,
                reason="для изображения output должен быть PNG или JPEG",
            )
        if config.audio is not None:
            return _outcome(
                item,
                CubeOutcomeStatus.FAILED,
                reason="config.audio допустим только для видео",
            )
        if config.audio_input is not None:
            raw = item.inputs.get(config.audio_input)
            if raw not in (None, ""):
                try:
                    path = resolve_input_path(raw, context, label="аудио")
                except InputPathError as ex:
                    return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
                if not path.is_file():
                    return _outcome(item, CubeOutcomeStatus.RETRY, reason="аудиодорожка не найдена")
                return _outcome(
                    item,
                    CubeOutcomeStatus.FAILED,
                    reason="внешняя аудиодорожка допустима только для видео",
                )
        values: Mapping[str, Any] = {}
        if style is not None or legacy is not None:
            raw_values = self._values(item, context)
            if raw_values is None:
                return _outcome(
                    item, CubeOutcomeStatus.FAILED, reason="texts и values должны быть словарями"
                )
            values = raw_values
        return self._render_image(
            item, media, output_path, style, legacy, style_font, values, format_spec, context
        )

    def _render_image(
        self,
        item: CubeItem,
        media: Path,
        output_path: Path,
        style: OverlayStyle | None,
        legacy: LegacyCardStyle | None,
        style_font: str,
        values: Mapping[str, Any],
        format_spec: _FormatSpec,
        context: CubeContext,
    ) -> CubeOutcome:
        """Draw the optional style layer over a decoded image and replace the output."""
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
            combined = base
            if style is not None:
                layer = render_layer(size[0], size[1], style, values, self._font_for(context))
                combined = Image.alpha_composite(base, layer)
            if legacy is not None:
                legacy_layer = render_legacy_card(
                    size[0],
                    size[1],
                    legacy,
                    _legacy_blocks(values),
                    self._font_for(context),
                    style_font,
                )
                combined = Image.alpha_composite(combined, legacy_layer)
            width, height = _image_target_size(format_spec, size)
            if width is not None and height is not None:
                if format_spec.crop == "pad":
                    fitted = ImageOps.contain(combined, (width, height))
                    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 255))
                    canvas.alpha_composite(
                        fitted, ((width - fitted.width) // 2, (height - fitted.height) // 2)
                    )
                    combined = canvas
                else:
                    combined = ImageOps.fit(combined, (width, height))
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
        style: OverlayStyle | None,
        legacy: LegacyCardStyle | None,
        style_font: str,
        format_spec: _FormatSpec,
        audio_spec: _AudioSpec | None,
        output_path: Path,
        context: CubeContext,
    ) -> CubeOutcome:
        """Probe a video, render an optional layer and composite through ffmpeg."""
        if output_path.suffix.lower() not in _OUTPUT_VIDEO_SUFFIXES:
            return _outcome(
                item,
                CubeOutcomeStatus.FAILED,
                reason="для видео output должен быть файлом .mp4",
            )
        values: Mapping[str, Any] = {}
        if style is not None or legacy is not None:
            raw_values = self._values(item, context)
            if raw_values is None:
                return _outcome(
                    item, CubeOutcomeStatus.FAILED, reason="texts и values должны быть словарями"
                )
            values = raw_values
        try:
            audio = self._resolve_video_audio(item, config, audio_spec, context)
        except InputPathError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
        except FileNotFoundError as ex:
            return _outcome(item, CubeOutcomeStatus.RETRY, reason=str(ex))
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
                legacy,
                style_font,
                values,
                context,
                facts,
                audio,
                format_spec,
                audio_spec,
            )
        except StyleError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))

    def _resolve_video_audio(
        self,
        item: CubeItem,
        config: OverlayCubeConfig,
        audio_spec: _AudioSpec | None,
        context: CubeContext,
    ) -> Path | None:
        """Resolve the external audio path for the requested audio mode."""
        need_music = audio_spec is not None and audio_spec.mode == "music"
        if audio_spec is not None and audio_spec.mode in {"keep", "silent"}:
            return None
        if config.audio_input is None:
            if need_music:
                raise InputPathError("config.audio.mode=music требует audio_input")
            return None
        raw = item.inputs.get(config.audio_input)
        if raw is None or raw == "":
            if need_music:
                raise InputPathError("config.audio.mode=music требует путь аудио в inputs")
            return None
        path = resolve_input_path(raw, context, label="аудио")
        if not path.is_file():
            raise FileNotFoundError(f"аудиодорожка не найдена: {raw}")
        return path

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
            return None, _outcome(item, CubeOutcomeStatus.RETRY, reason=str(ex))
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
        style: OverlayStyle | None,
        legacy: LegacyCardStyle | None,
        style_font: str,
        values: Mapping[str, Any],
        context: CubeContext,
        facts: VideoFacts,
        audio: Path | None,
        format_spec: _FormatSpec,
        audio_spec: _AudioSpec | None,
    ) -> CubeOutcome:
        """Render an optional layer, run ffmpeg once and atomically replace output."""
        layer_path: Path | None = None
        temp_output: Path | None = None
        moved = False
        try:
            if style is not None or legacy is not None:
                layer_path, temp_output = _create_video_temps(output_path)
                layer = (
                    render_layer(facts.width, facts.height, style, values, self._font_for(context))
                    if style is not None
                    else Image.new("RGBA", (facts.width, facts.height), (0, 0, 0, 0))
                )
                if legacy is not None:
                    legacy_layer = render_legacy_card(
                        facts.width,
                        facts.height,
                        legacy,
                        _legacy_blocks(values),
                        self._font_for(context),
                        style_font,
                    )
                    layer = Image.alpha_composite(layer, legacy_layer)
                layer.save(layer_path, format="PNG")
            else:
                output_path.parent.mkdir(parents=True, exist_ok=True)
                fd, name = tempfile.mkstemp(
                    dir=output_path.parent,
                    prefix=f".{output_path.stem}.",
                    suffix=output_path.suffix,
                )
                os.close(fd)
                temp_output = Path(name)
            command = _ffmpeg_command(
                media,
                layer_path,
                temp_output,
                audio,
                source_audio=facts.has_audio,
                format_spec=format_spec,
                audio_spec=audio_spec,
                facts=facts,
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
        except CubePermanentError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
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
        if audio_spec is not None:
            mode = audio_spec.mode
        elif audio is not None:
            mode = "music"
        elif facts.has_audio:
            mode = "keep"
        else:
            mode = "silent"
        has_audio = mode == "music" or (mode == "keep" and facts.has_audio)
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs={
                "media": str(output_path),
                "kind": "video",
                "has_audio": has_audio,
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
