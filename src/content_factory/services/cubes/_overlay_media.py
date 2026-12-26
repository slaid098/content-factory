"""Format, audio and single-pass ffmpeg command helpers of the overlay cube."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.services.cubes._local import MEDIA_INPUT_ARGS, VideoFacts

_DEFAULT_CRF = 18
_DEFAULT_PRESET = "fast"
_AUDIO_INPUT_ARGS = (
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mp4,m4a,mov,mp3,aac,wav,ogg,flac,opus,matroska,webm",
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
_AUDIO_MAX_SECONDS = 6.0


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


def _audio_mode(
    audio_spec: _AudioSpec | None,
    audio: Path | None,
    source_audio: bool,
) -> str:
    """Resolve the effective audio mode and validate the music source."""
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
    return mode


def _source_inputs(
    command: list[str],
    layer: Path | None,
    audio: Path | None,
    mode: str,
    audio_spec: _AudioSpec | None,
) -> int | None:
    """Append layer and music inputs to the command and return the audio index."""
    if layer is not None:
        command += ["-protocol_whitelist", "file", "-i", str(layer)]
    if mode != "music" or audio is None:
        return None
    audio_index = 2 if layer is not None else 1
    command += [*_AUDIO_INPUT_ARGS]
    if audio_spec is None or audio_spec.loop:
        command += ["-stream_loop", "-1"]
    command += ["-i", str(audio)]
    return audio_index


def _audio_cut_duration(format_spec: _FormatSpec, facts: VideoFacts | None) -> float:
    """Return the music length: the trimmed clip length capped at six seconds.

    The video chain trims ``start`` seconds first, so the clip is shorter than
    the source by that amount; an explicit ``duration`` is itself limited by
    the remaining source length. The music must end with the clip, but it must
    never stretch the final video beyond the clip length.
    """
    length = format_spec.duration
    source_duration = None if facts is None else facts.duration
    if source_duration is not None:
        remaining = max(0.0, float(source_duration) - format_spec.start)
        length = remaining if length is None else min(float(length), remaining)
    if length is None:
        return _AUDIO_MAX_SECONDS
    return min(float(length), _AUDIO_MAX_SECONDS)


def _music_output_args(
    audio_index: int,
    audio_spec: _AudioSpec | None,
    duration: float,
) -> list[str]:
    """Return the audio mapping/filter arguments for the music mode.

    Only the audio stream is trimmed: output-level ``-t``/``-shortest`` would
    cut the video as well, and a long clip must keep its full length. The
    filter ends the music exactly with the clip and caps it at six seconds.
    """
    mix = audio_spec or _AudioSpec(mode="music")
    return [
        "-map",
        f"{audio_index}:a",
        "-af",
        f"volume={mix.volume:g},afade=t=in:st=0:d={mix.fade_in:g},"
        f"atrim=end={duration:g},asetpts=PTS-STARTPTS",
        "-c:a",
        mix.codec,
        "-b:a",
        mix.bitrate,
    ]


def _keep_output_args(spec: _FormatSpec, audio_spec: _AudioSpec | None) -> list[str]:
    """Return the audio mapping/trim arguments for the keep mode."""
    bitrate = audio_spec.bitrate if audio_spec is not None else "128k"
    codec = audio_spec.codec if audio_spec is not None else "aac"
    args = ["-map", "0:a?", "-c:a", codec, "-b:a", bitrate]
    keep_trim: list[str] = []
    if spec.start > 0:
        keep_trim.append(f"start={spec.start:g}")
    if spec.duration is not None:
        keep_trim.append(f"duration={spec.duration:g}")
    if keep_trim:
        args += ["-af", f"atrim={':'.join(keep_trim)},asetpts=PTS-STARTPTS"]
    return args


def _encode_args(spec: _FormatSpec, output: Path) -> list[str]:
    """Return the shared H.264 tail of the final ffmpeg command."""
    return [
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
    mode = _audio_mode(audio_spec, audio, source_audio)
    command = ["ffmpeg", "-y", "-v", "error", *MEDIA_INPUT_ARGS, "-i", str(source)]
    audio_index = _source_inputs(command, layer, audio, mode, audio_spec)
    command += ["-filter_complex", _video_filters(layer, spec, facts), "-map", "[v]"]
    if mode == "music" and audio_index is not None:
        command += _music_output_args(
            audio_index,
            audio_spec,
            _audio_cut_duration(spec, facts),
        )
    elif mode == "keep":
        command += _keep_output_args(spec, audio_spec)
    else:
        command += ["-an"]
    command += _encode_args(spec, output)
    return command
