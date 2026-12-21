"""Validated style DTOs of the local overlay cube."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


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
    background: Any = None
    align: str = "left"
    line_height: float = 1.2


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


@dataclass(frozen=True, slots=True)
class OverlayCubeConfig:
    """Relative output path, audio input name and raw style mapping."""

    output: str
    style: Mapping[str, Any]
    audio_input: str | None = None


__all__ = [
    "OverlayBlock",
    "OverlayCubeConfig",
    "OverlayDecoration",
    "OverlayStyle",
]
