"""Validated configuration DTOs of the local check cube."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ImageCheckConfig:
    """Formats, size and byte limits of one image check batch."""

    formats: tuple[str, ...] = ("png", "jpeg")
    width: int | None = None
    height: int | None = None
    min_bytes: int = 0


@dataclass(frozen=True, slots=True)
class VideoCheckConfig:
    """Geometry, duration, audio and byte limits of one video check batch."""

    width: int | None = None
    height: int | None = None
    fps: float | None = None
    min_bytes: int = 10240
    duration_seconds: float | None = None
    duration_tolerance: float | None = None
    audio: str = "any"


@dataclass(frozen=True, slots=True)
class CheckCubeConfig:
    """Kind and matching settings block of one check batch."""

    kind: str
    image: ImageCheckConfig | None = None
    video: VideoCheckConfig | None = None


__all__ = ["CheckCubeConfig", "ImageCheckConfig", "VideoCheckConfig"]
