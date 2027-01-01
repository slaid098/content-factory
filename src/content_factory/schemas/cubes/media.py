"""Probed facts about one media file shared by the local cubes."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class VideoFacts:
    """Facts about one video reported by ffprobe."""

    duration: float | None
    width: int
    height: int
    has_video: bool
    has_audio: bool
    fps: float | None = None


__all__ = ["VideoFacts"]
