"""Local check cube: validates images and videos against data config."""

from __future__ import annotations

import math
import subprocess
import warnings
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from PIL import Image

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.check import (
    CheckCubeConfig,
    ImageCheckConfig,
    VideoCheckConfig,
)
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.services.cubes._local import (
    InputPathError,
    MediaReadError,
    ToolUnavailableError,
    VideoFacts,
    normalize_probed,
    resolve_input_path,
)
from content_factory.services.cubes._local import (
    probe_video as _default_probe_video,
)
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.validation import run_local_batch

_IMAGE_FORMATS = frozenset({"png", "jpeg"})
_IMAGE_KEYS = frozenset({"formats", "width", "height", "min_bytes"})
_VIDEO_KEYS = frozenset(
    {
        "width",
        "height",
        "fps",
        "min_bytes",
        "duration_seconds",
        "duration_tolerance",
        "audio",
    }
)
_AUDIO_MODES = frozenset({"required", "forbidden", "any"})
_DEFAULT_VIDEO_MIN_BYTES = 10240
_DEFAULT_DURATION_RATIO = 0.15
_DEFAULT_DURATION_TOLERANCE = 0.75
_FPS_EPSILON = 1e-3


def _reject_unknown(mapping: Mapping[str, Any], allowed: frozenset[str], label: str) -> None:
    """Raise a permanent error for unknown config keys."""
    unknown = sorted(str(key) for key in mapping if key not in allowed)
    if unknown:
        raise CubePermanentError(f"{label}: неизвестные ключи {', '.join(unknown)}")


def _optional_positive_int(mapping: Mapping[str, Any], key: str, label: str) -> int | None:
    """Read an optional positive integer setting."""
    if key not in mapping:
        return None
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CubePermanentError(f"{label}.{key} должен быть целым > 0")
    return value


def _min_bytes(mapping: Mapping[str, Any], label: str, default: int) -> int:
    """Read a non-negative byte threshold."""
    if "min_bytes" not in mapping:
        return default
    value = mapping["min_bytes"]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CubePermanentError(f"{label}.min_bytes должен быть целым >= 0")
    return value


def _positive_float(mapping: Mapping[str, Any], key: str, label: str) -> float | None:
    """Read an optional positive finite number."""
    if key not in mapping:
        return None
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise CubePermanentError(f"{label}.{key} должен быть числом")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise CubePermanentError(f"{label}.{key} должен быть положительным числом")
    return number


def _image_config(raw: Mapping[str, Any]) -> ImageCheckConfig:
    """Validate the image block of check config."""
    _reject_unknown(raw, _IMAGE_KEYS, "config.image")
    formats = ("png", "jpeg")
    if "formats" in raw:
        value = raw["formats"]
        if not isinstance(value, list | tuple) or not value:
            raise CubePermanentError("config.image.formats должен быть непустым списком")
        if any(not isinstance(item, str) or item not in _IMAGE_FORMATS for item in value):
            raise CubePermanentError("config.image.formats: допустимы только png и jpeg")
        formats = tuple(dict.fromkeys(value))
    return ImageCheckConfig(
        formats=formats,
        width=_optional_positive_int(raw, "width", "config.image"),
        height=_optional_positive_int(raw, "height", "config.image"),
        min_bytes=_min_bytes(raw, "config.image", 0),
    )


def _video_config(raw: Mapping[str, Any]) -> VideoCheckConfig:
    """Validate the video block of check config."""
    _reject_unknown(raw, _VIDEO_KEYS, "config.video")
    duration = _positive_float(raw, "duration_seconds", "config.video")
    tolerance = _positive_float(raw, "duration_tolerance", "config.video")
    if tolerance is not None and duration is None:
        raise CubePermanentError("config.video.duration_tolerance требует duration_seconds")
    audio = raw.get("audio", "any")
    if not isinstance(audio, str) or audio not in _AUDIO_MODES:
        raise CubePermanentError("config.video.audio должен быть required, forbidden или any")
    return VideoCheckConfig(
        width=_optional_positive_int(raw, "width", "config.video"),
        height=_optional_positive_int(raw, "height", "config.video"),
        fps=_positive_float(raw, "fps", "config.video"),
        min_bytes=_min_bytes(raw, "config.video", _DEFAULT_VIDEO_MIN_BYTES),
        duration_seconds=duration,
        duration_tolerance=tolerance,
        audio=audio,
    )


def _parse_config(config: Mapping[str, Any]) -> CheckCubeConfig:
    """Validate check config before any item is inspected."""
    if not isinstance(config, Mapping):
        raise CubePermanentError("config кубика check должен быть словарём")
    _reject_unknown(config, frozenset({"kind", "image", "video"}), "config кубика check")
    kind = config.get("kind")
    if kind not in {"image", "video"}:
        raise CubePermanentError("config.kind кубика check должен быть image или video")
    has_image = "image" in config
    has_video = "video" in config
    if has_image == has_video:
        raise CubePermanentError(
            "config проверки должен содержать ровно один блок: image или video"
        )
    if kind == "image":
        if not has_image:
            raise CubePermanentError("config.kind=image требует блок image")
        block = config["image"]
        if not isinstance(block, Mapping):
            raise CubePermanentError("config.image должен быть словарём")
        return CheckCubeConfig(kind="image", image=_image_config(block))
    if not has_video:
        raise CubePermanentError("config.kind=video требует блок video")
    block = config["video"]
    if not isinstance(block, Mapping):
        raise CubePermanentError("config.video должен быть словарём")
    return CheckCubeConfig(kind="video", video=_video_config(block))


def _image_problem(
    path: Path,
    config: ImageCheckConfig,
) -> tuple[str | None, dict[str, Any] | None, bool]:
    """Return a rejection reason, measured facts and whether reading failed."""
    try:
        size = path.stat().st_size
    except OSError:
        return "файл изображения недоступен", None, True
    if size == 0:
        return "файл пуст", None, False
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                real_format = image.format
                if real_format not in {"PNG", "JPEG"}:
                    return f"неподдерживаемый формат изображения: {real_format}", None, False
                normalized = "png" if real_format == "PNG" else "jpeg"
                if normalized not in config.formats:
                    return f"формат {normalized} не разрешён конфигом", None, False
                image.load()
                width, height = image.size
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        return "слишком большое изображение", None, False
    except PermissionError:
        return "нет доступа к файлу изображения", None, True
    except (OSError, ValueError):
        return "не удалось декодировать изображение", None, False
    problem = _image_rules(width, height, size, config)
    if problem is not None:
        return problem, None, False
    return None, {"width": width, "height": height, "bytes": size}, False


def _image_rules(width: int, height: int, size: int, config: ImageCheckConfig) -> str | None:
    """Check measured image facts against configured rules."""
    if size < config.min_bytes:
        return f"файл меньше min_bytes: {size} < {config.min_bytes}"
    if config.width is not None and width != config.width:
        return f"ширина {width} не совпадает с {config.width}"
    if config.height is not None and height != config.height:
        return f"высота {height} не совпадает с {config.height}"
    return None


def _audio_problem(facts: VideoFacts, mode: str) -> str | None:
    """Return an audio rule violation for one probed video."""
    if mode == "required" and not facts.has_audio:
        return "в видео нет аудиодорожки"
    if mode == "forbidden" and facts.has_audio:
        return "аудиодорожка запрещена конфигом"
    return None


def _fps_problem(facts: VideoFacts, expected: float) -> str | None:
    """Return an fps mismatch for one probed video."""
    if facts.fps is None:
        return "не удалось определить fps видео"
    if not math.isclose(facts.fps, expected, rel_tol=0.0, abs_tol=_FPS_EPSILON):
        return f"fps {facts.fps:g} не совпадает с {expected:g}"
    return None


def _duration_problem(facts: VideoFacts, config: VideoCheckConfig) -> str | None:
    """Check duration against inclusive bounds.

    An explicitly configured ``duration_tolerance`` is used as-is; the
    ``max(0.75, 0.15 * duration)`` heuristic only fills in a missing tolerance
    for legacy configs.
    """
    expected = config.duration_seconds
    if expected is None:
        return None
    if facts.duration is None:
        return "не удалось определить длительность видео"
    tolerance = config.duration_tolerance
    if tolerance is None:
        tolerance = max(_DEFAULT_DURATION_TOLERANCE, expected * _DEFAULT_DURATION_RATIO)
    lower = expected - tolerance
    upper = expected + tolerance
    if facts.duration < lower or facts.duration > upper:
        return f"длительность {facts.duration:.2f} с вне допуска {expected:.2f} ± {tolerance:.2f} с"
    return None


def _video_outputs(path: Path, facts: VideoFacts, size: int) -> dict[str, Any]:
    """Build successful check outputs from probed video facts."""
    outputs: dict[str, Any] = {
        "media": str(path),
        "kind": "video",
        "width": facts.width,
        "height": facts.height,
        "bytes": size,
    }
    if facts.duration is not None:
        outputs["duration"] = facts.duration
    if facts.fps is not None:
        outputs["fps"] = facts.fps
    return outputs


def _video_problem(
    facts: VideoFacts,
    size: int,
    config: VideoCheckConfig,
) -> str | None:
    """Check probed video facts against the configured video rules."""
    if not facts.has_video:
        return "в файле нет видеопотока"
    if size < config.min_bytes:
        return f"файл меньше min_bytes: {size} < {config.min_bytes}"
    if config.width is not None and facts.width != config.width:
        return f"ширина {facts.width} не совпадает с {config.width}"
    if config.height is not None and facts.height != config.height:
        return f"высота {facts.height} не совпадает с {config.height}"
    if config.fps is not None:
        fps = _fps_problem(facts, config.fps)
        if fps is not None:
            return fps
    audio = _audio_problem(facts, config.audio)
    if audio is not None:
        return audio
    return _duration_problem(facts, config)


def _call_probe(probe: Callable[..., object], path: Path, timeout: float) -> object:
    """Call an injected probe port with or without a timeout keyword."""
    try:
        return probe(path, timeout=timeout)
    except TypeError as ex:
        if "timeout" not in str(ex):
            raise
        return probe(path)


def _probe_media(path: Path, timeout: float) -> object:
    """Default probe seam replaced in tests."""
    return _default_probe_video(path, timeout=timeout)


_PASSPORT = CubePassport(
    name="check",
    work_type=WorkType.LOCAL,
    description="Локальная проверка изображений и видео по параметрам конфига.",
)


class CheckCube:
    """Local check cube with an injectable ffprobe port."""

    def __init__(
        self,
        *,
        probe: Callable[..., object] | None = None,
        timeout: float = 60.0,
    ) -> None:
        """Store the optional injected probe port and timeout."""
        self._probe = probe or _probe_media
        self._timeout = timeout

    @property
    def passport(self) -> CubePassport:
        """Passport of the local check cube."""
        return _PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Validate config and check every media item."""
        return run_local_batch(items, config, _parse_config, self._check_item, context)

    def _check_item(
        self,
        item: CubeItem,
        config: CheckCubeConfig,
        context: CubeContext,
    ) -> CubeOutcome:
        """Check one item and map failures to cube outcomes."""
        try:
            path = resolve_input_path(item.inputs.get("media"), context)
        except InputPathError as ex:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason=str(ex))
        if not path.is_file():
            return _outcome(item, CubeOutcomeStatus.FAILED, reason="файл не найден")
        if config.kind == "image":
            return self._check_image(item, path, config.image)
        return self._check_video(item, path, config.video)

    def _check_image(
        self,
        item: CubeItem,
        path: Path,
        config: ImageCheckConfig | None,
    ) -> CubeOutcome:
        """Check one image and return facts or a rejection."""
        assert config is not None
        problem, facts, unreadable = _image_problem(path, config)
        if problem is not None or facts is None:
            status = CubeOutcomeStatus.FAILED if unreadable else CubeOutcomeStatus.REJECTED
            return _outcome(
                item,
                status,
                reason=problem or "изображение отклонено",
            )
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs={"media": str(path), "kind": "image", **facts},
        )

    def _check_video(
        self,
        item: CubeItem,
        path: Path,
        config: VideoCheckConfig | None,
    ) -> CubeOutcome:
        """Probe one video and check its facts against config."""
        assert config is not None
        try:
            raw = _call_probe(self._probe, path, self._timeout)
        except (ToolUnavailableError, TimeoutError, subprocess.TimeoutExpired) as ex:
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=str(ex) or "ffprobe недоступен",
            )
        except MediaReadError as ex:
            return _outcome(item, CubeOutcomeStatus.REJECTED, reason=str(ex))
        except PermissionError as ex:
            return _outcome(
                item,
                CubeOutcomeStatus.FAILED,
                reason=f"нет доступа к видео: {ex}",
            )
        except OSError as ex:
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason=f"ffprobe недоступен: {ex}",
            )
        if raw is None:
            return _outcome(
                item,
                CubeOutcomeStatus.REJECTED,
                reason="не удалось прочитать видео",
            )
        try:
            facts = normalize_probed(raw)
        except (TypeError, ValueError) as ex:
            return _outcome(
                item,
                CubeOutcomeStatus.REJECTED,
                reason=f"некорректные данные ffprobe: {ex}",
            )
        try:
            size = path.stat().st_size
        except OSError:
            return _outcome(item, CubeOutcomeStatus.FAILED, reason="файл видео недоступен")
        problem = _video_problem(facts, size, config)
        if problem is not None:
            return _outcome(item, CubeOutcomeStatus.REJECTED, reason=problem)
        return _outcome(
            item,
            CubeOutcomeStatus.OK,
            outputs=_video_outputs(path, facts, size),
        )


__all__ = ["CheckCube"]
