"""Validated style DTOs of the local overlay cube."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class OverlayStroke:
    """Text outline colour and width, absolute and/or relative to the font size."""

    color: Any
    width: float = 0.0
    scale: float = 0.0
    min_width: float = 0.0

    def width_for(self, size: float) -> float:
        """Resolve the outline width for one font size."""
        if self.scale > 0:
            return max(self.min_width, self.scale * size)
        return max(self.min_width, self.width)


@dataclass(frozen=True, slots=True)
class OverlayShadow:
    """Text shadow offset, opacity and colour."""

    dx: float = 0.0
    dy: float = 0.0
    alpha: int = 255
    color: Any = "#000000"


@dataclass(frozen=True, slots=True)
class OverlayBackground:
    """Block plate: fill, corner radius, outline and optional text-hugging padding."""

    color: Any
    radius: float = 0.0
    outline: Any = None
    stroke: float = 0.0
    padding: tuple[float, float] | None = None


@dataclass(frozen=True, slots=True)
class OverlayBlock:
    """One text block with explicit geometry, font, colour and template."""

    x: float
    y: float
    width: float
    height: float
    size: float
    template: str
    font: str
    color: Any
    background: OverlayBackground | None = None
    align: str = "left"
    line_height: float = 1.2
    vertical_align: str = "center"
    stroke: OverlayStroke | None = None
    shadow: OverlayShadow | None = None
    min_size: float | None = None


@dataclass(frozen=True, slots=True)
class OverlayDecoration:
    """One decorative primitive or footer with explicit geometry and colours."""

    kind: str
    x: float
    y: float
    width: float
    height: float
    color: Any
    template: str | None = None
    size: float | None = None
    font: str | None = None
    align: str = "left"
    line_height: float = 1.2
    x1: float | None = None
    y1: float | None = None
    x2: float | None = None
    y2: float | None = None
    outline: Any = None
    stroke: float = 1.0
    radius: float = 0.0
    text_stroke: OverlayStroke | None = None
    shadow: OverlayShadow | None = None
    vertical_align: str = "center"


@dataclass(frozen=True, slots=True)
class OverlayStyle:
    """Resolved data-driven style: palette, blocks and decorations."""

    font: str
    palette: Mapping[str, Any]
    blocks: tuple[OverlayBlock, ...]
    decorations: tuple[OverlayDecoration, ...]
    color: Any = None
    font_size: float | None = None
    line_height: float = 1.2
    emoji_font: str | None = None


@dataclass(frozen=True, slots=True)
class OverlayCubeConfig:
    """Relative output path, audio sources, raw style and format/audio specs."""

    output: str
    style: Mapping[str, Any] | None
    audio_input: str | None = None
    audio_tracks: tuple[str, ...] = ()
    audio_rotation: str = "music"
    format: Mapping[str, Any] | None = None
    audio: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class LegacyCardStyle:
    """Legacy profile card geometry, colours and footer settings."""

    size: float = 0.06
    block1_y: float = 0.62
    block2_y: float | None = None
    gap: float = 0.05
    hug_text: bool = False
    keep_lines: bool = False
    max_text_width: float = 0.86
    card_width: float | None = None
    text_pad_x: float = 0.04
    cta_scale: float = 1.0
    cta_divider: bool = False
    merge_blocks: bool = False
    text_color: str = "#000000"
    text_bg_color: str = "#FFFFFF"
    text_bg_alpha: int = 255
    block2_bg: str | None = None
    block2_text: str | None = None
    block2_alpha: int | None = None
    footer_text: str | None = None
    footer_note: str | None = None
    footer_size: float = 0.026
    footer_color: str = "#FFFFFF"
    footer_alpha: int = 170
    footer_gap: float = 0.014
    footer_accent: str | None = None


__all__ = [
    "LegacyCardStyle",
    "OverlayBackground",
    "OverlayBlock",
    "OverlayCubeConfig",
    "OverlayDecoration",
    "OverlayShadow",
    "OverlayStroke",
    "OverlayStyle",
]
