"""Local overlay cube: applies a data-driven style to an image or video."""

from __future__ import annotations

import contextlib
import os
import subprocess
import tempfile
import warnings
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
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
from content_factory.services.cubes._overlay_fonts import (
    _emoji_font_source,
    _font_source,
    _load_font,
)
from content_factory.services.cubes._overlay_media import (
    _AudioSpec,
    _ffmpeg_command,
    _FormatSpec,
    _image_target_size,
    _parse_audio,
    _parse_format,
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
_CONFIG_KEYS = frozenset(
    {"output", "style", "audio_input", "audio_tracks", "audio_rotation", "format", "audio"}
)
_FILE_MODE = 0o644
_MAX_STDERR = 400


class _AudioRotationError(Exception):
    """Raised when the rotation state cannot name the next track of an item."""


def _rotation_now(context: CubeContext) -> datetime:
    """Return the pass timestamp bound to the durable state, if any."""
    now = getattr(context.state, "now", None)
    return now if isinstance(now, datetime) else datetime.now(UTC)


def _audio_tracks(raw: object) -> tuple[str, ...]:
    """Validate the optional ``audio_tracks`` list of profile tracks."""
    if raw is None:
        return ()
    if not isinstance(raw, list | tuple) or not raw:
        raise CubePermanentError("config.audio_tracks должен быть непустым списком")
    tracks: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip() or "\x00" in entry:
            raise CubePermanentError("config.audio_tracks должен содержать пути треков")
        tracks.append(entry.strip())
    return tuple(tracks)


def _rotation_key(raw: object) -> str:
    """Validate the optional rotation state key of the overlay config."""
    if raw is None:
        return "music"
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise CubePermanentError("config.audio_rotation должен быть непустой строкой")
    return raw.strip()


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
            audio_tracks=_audio_tracks(config.get("audio_tracks")),
            audio_rotation=_rotation_key(config.get("audio_rotation")),
            format=dict(format_spec) if isinstance(format_spec, Mapping) else None,
            audio=dict(audio_spec) if isinstance(audio_spec, Mapping) else None,
        ),
        output_path,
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


def _load_rgba_image(
    media: Path,
) -> tuple[Image.Image, tuple[int, int]] | str:
    """Open a supported image as RGBA or return a failure reason."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(media) as source:
            if source.format not in {"PNG", "JPEG"}:
                return f"неподдерживаемый формат изображения: {source.format}"
            source.load()
            size = source.size
            base = source.convert("RGBA")
    return base, size


def _render_styled_image(
    base: Image.Image,
    size: tuple[int, int],
    style: OverlayStyle | None,
    legacy: LegacyCardStyle | None,
    style_font: str,
    values: Mapping[str, Any],
    font_for: Callable[[str, float], ImageFont.FreeTypeFont | ImageFont.ImageFont],
    emoji_font_for: Callable[[float], ImageFont.FreeTypeFont | ImageFont.ImageFont | None]
    | None = None,
) -> Image.Image:
    """Composite the modern style and/or legacy card over an image."""
    combined = base
    if style is not None:
        layer = render_layer(
            size[0],
            size[1],
            style,
            values,
            font_for,
            emoji_font_for=emoji_font_for,
        )
        combined = Image.alpha_composite(base, layer)
    if legacy is not None:
        legacy_layer = render_legacy_card(
            size[0], size[1], legacy, _legacy_blocks(values), font_for, style_font
        )
        combined = Image.alpha_composite(combined, legacy_layer)
    return combined


def _fit_image_format(
    combined: Image.Image,
    format_spec: _FormatSpec,
    size: tuple[int, int],
) -> Image.Image:
    """Resize or pad an image to the configured output dimensions."""
    width, height = _image_target_size(format_spec, size)
    if width is None or height is None:
        return combined
    if format_spec.crop == "pad":
        fitted = ImageOps.contain(combined, (width, height))
        canvas = Image.new("RGBA", (width, height), (0, 0, 0, 255))
        canvas.alpha_composite(fitted, ((width - fitted.width) // 2, (height - fitted.height) // 2))
        return canvas
    return ImageOps.fit(combined, (width, height))


def _write_image(
    output_path: Path,
    combined: Image.Image,
) -> None:
    """Save an image atomically using the output suffix format."""
    image_format = "PNG" if output_path.suffix.lower() == ".png" else "JPEG"
    if image_format == "JPEG":
        combined = combined.convert("RGB")
    atomic_replace(
        output_path,
        lambda temp: combined.save(temp, format=image_format),
        mode=_FILE_MODE,
    )


def _allocate_video_temp(output_path: Path) -> Path:
    """Create an empty temporary output file for the ffmpeg pass."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        dir=output_path.parent,
        prefix=f".{output_path.stem}.",
        suffix=output_path.suffix,
    )
    _close_fd(fd)
    return Path(name)


def _has_audio_output(
    audio_spec: _AudioSpec | None,
    audio: Path | None,
    source_audio: bool,
) -> bool:
    """Return whether the final video will carry an audio stream."""
    if audio_spec is not None:
        mode = audio_spec.mode
    elif audio is not None:
        mode = "music"
    elif source_audio:
        mode = "keep"
    else:
        mode = "silent"
    return mode == "music" or (mode == "keep" and source_audio)


def _video_ok_outcome(
    item: CubeItem,
    output_path: Path,
    audio_spec: _AudioSpec | None,
    audio: Path | None,
    source_audio: bool,
) -> CubeOutcome:
    """Build the successful outcome of a completed video pass."""
    return _outcome(
        item,
        CubeOutcomeStatus.OK,
        outputs={
            "media": str(output_path),
            "kind": "video",
            "has_audio": _has_audio_output(audio_spec, audio, source_audio),
        },
    )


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
        if parsed.audio_tracks and parsed.audio_input is not None:
            raise CubePermanentError(
                "config.audio_tracks и config.audio_input взаимоисключающи: выберите один режим"
            )
        if parsed.audio_tracks and audio_spec is not None and audio_spec.mode != "music":
            raise CubePermanentError("config.audio_tracks требует audio.mode=music")
        if (
            audio_spec is not None
            and audio_spec.mode == "music"
            and parsed.audio_input is None
            and not parsed.audio_tracks
        ):
            raise CubePermanentError("config.audio.mode=music требует audio_input или audio_tracks")
        if audio_spec is not None and output_path.suffix.lower() in _IMAGE_SUFFIXES:
            raise CubePermanentError("config.audio допустим только для видео")
        if parsed.audio_tracks and output_path.suffix.lower() in _IMAGE_SUFFIXES:
            raise CubePermanentError("config.audio_tracks допустим только для видео")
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
        sources: dict[str, str | Path] = {}

        def load(raw: str, size: float) -> Any:
            key = (raw, int(round(size)))
            if key in cache:
                return cache[key]
            try:
                source = sources.get(raw)
                if source is None:
                    source = _font_source(raw, context)
                    sources[raw] = source
                font = self._font_loader(source, size)
            except OSError as ex:
                raise StyleError(f"не удалось открыть шрифт {raw}") from ex
            cache[key] = font
            return font

        return load

    def _emoji_font_for(
        self,
        requested: str | None,
        context: CubeContext,
    ) -> Callable[[float], ImageFont.FreeTypeFont | ImageFont.ImageFont | None] | None:
        """Build a cached emoji font loader, returning ``None`` when unavailable."""
        source = _emoji_font_source(requested, context)
        if source is None:
            return None
        cache: dict[int, Any] = {}

        def load(size: float) -> Any:
            key = int(round(size))
            if key in cache:
                return cache[key]
            try:
                font = self._font_loader(source, size)
            except (OSError, ValueError, StyleError):
                return None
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
            loaded = _load_rgba_image(media)
            if isinstance(loaded, str):
                return _outcome(item, CubeOutcomeStatus.FAILED, reason=loaded)
            base, size = loaded
            combined = base
            if style is not None or legacy is not None:
                emoji_font_for = (
                    self._emoji_font_for(style.emoji_font, context) if style is not None else None
                )
                combined = _render_styled_image(
                    base,
                    size,
                    style,
                    legacy,
                    style_font,
                    values,
                    self._font_for(context),
                    emoji_font_for,
                )
            combined = _fit_image_format(combined, format_spec, size)
            _write_image(output_path, combined)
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
        except (FileNotFoundError, _AudioRotationError) as ex:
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
        if config.audio_tracks:
            return self._rotation_track(item, config, context)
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

    def _rotation_track(
        self,
        item: CubeItem,
        config: OverlayCubeConfig,
        context: CubeContext,
    ) -> Path:
        """Pick the next track of the circular rotation through the DB state."""
        tracks = config.audio_tracks
        if len(tracks) == 1:
            return self._track_path(tracks[0], context)
        store = getattr(context.state, "audio_rotation", None)
        if store is None:
            raise CubePermanentError("состояние ротации аудио не привязано к базе")
        owner = context.owner_id
        if not isinstance(owner, str) or not owner:
            raise CubePermanentError("кубик overlay требует context.owner_id для ротации аудио")
        try:
            index = store.claim(
                profile_id=owner,
                rotation_key=config.audio_rotation,
                track_count=len(tracks),
                item_key=item.key,
                now=_rotation_now(context),
            )
        except CubePermanentError:
            raise
        except Exception as ex:  # noqa: BLE001 — DB errors are retryable for the item
            raise _AudioRotationError(f"не удалось выбрать трек ротации: {ex}") from ex
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(tracks):
            raise _AudioRotationError("ротация аудио вернула недопустимый индекс трека")
        return self._track_path(tracks[index], context)

    def _track_path(self, raw: str, context: CubeContext) -> Path:
        """Resolve one rotation track and prove the file is readable."""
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

    def _render_video_layer(
        self,
        context: CubeContext,
        style: OverlayStyle | None,
        legacy: LegacyCardStyle | None,
        style_font: str,
        values: Mapping[str, Any],
        facts: VideoFacts,
    ) -> Image.Image | None:
        """Render the optional combined style/legacy video overlay layer."""
        if style is None and legacy is None:
            return None
        font_for = self._font_for(context)
        emoji_font_for = (
            self._emoji_font_for(style.emoji_font, context) if style is not None else None
        )
        layer = (
            render_layer(
                facts.width,
                facts.height,
                style,
                values,
                font_for,
                emoji_font_for=emoji_font_for,
            )
            if style is not None
            else Image.new("RGBA", (facts.width, facts.height), (0, 0, 0, 0))
        )
        if legacy is not None:
            legacy_layer = render_legacy_card(
                facts.width,
                facts.height,
                legacy,
                _legacy_blocks(values),
                font_for,
                style_font,
            )
            layer = Image.alpha_composite(layer, legacy_layer)
        return layer

    def _run_video_pass(
        self,
        item: CubeItem,
        media: Path,
        temp_output: Path,
        layer_path: Path | None,
        audio: Path | None,
        facts: VideoFacts,
        format_spec: _FormatSpec,
        audio_spec: _AudioSpec | None,
        output_path: Path,
    ) -> CubeOutcome | None:
        """Run the single ffmpeg pass and atomically replace the final video."""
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
        return None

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
            layer = self._render_video_layer(context, style, legacy, style_font, values, facts)
            if layer is not None:
                layer_path, temp_output = _create_video_temps(output_path)
                layer.save(layer_path, format="PNG")
            else:
                temp_output = _allocate_video_temp(output_path)
            failure = self._run_video_pass(
                item,
                media,
                temp_output,
                layer_path,
                audio,
                facts,
                format_spec,
                audio_spec,
                output_path,
            )
            if failure is not None:
                return failure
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
        return _video_ok_outcome(item, output_path, audio_spec, audio, facts.has_audio)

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
