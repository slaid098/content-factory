"""Validated style parsing and colour resolution of the local overlay cube."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

from content_factory.exceptions.cubes import StyleError
from content_factory.schemas.cubes.overlay import (
    OverlayBackground,
    OverlayBlock,
    OverlayDecoration,
    OverlayShadow,
    OverlayStroke,
    OverlayStyle,
)
from content_factory.services.cubes._overlay_card import LEGACY_CARD_KEYS, _is_legacy_style

_STYLE_KEYS = frozenset(
    {
        "font",
        "emoji_font",
        "size",
        "font_size",
        "color",
        "text_color",
        "colors",
        "blocks",
        "decorations",
        "line_height",
    }
)
_BLOCK_KEYS = frozenset(
    {
        "x",
        "y",
        "width",
        "height",
        "size",
        "font_size",
        "min_size",
        "template",
        "text",
        "color",
        "background",
        "align",
        "vertical_align",
        "valign",
        "font",
        "line_height",
        "stroke",
        "shadow",
    }
)
_DECORATION_KEYS = frozenset(
    {
        "type",
        "kind",
        "x",
        "y",
        "width",
        "height",
        "x1",
        "y1",
        "x2",
        "y2",
        "color",
        "fill",
        "outline",
        "stroke",
        "thickness",
        "shadow",
        "size",
        "font_size",
        "template",
        "text",
        "align",
        "vertical_align",
        "valign",
        "font",
        "line_height",
        "radius",
    }
)
_STROKE_KEYS = frozenset({"color", "width", "scale", "min_width"})
_SHADOW_KEYS = frozenset({"dx", "dy", "alpha", "color"})
_BACKGROUND_KEYS = frozenset({"color", "fill", "radius", "outline", "stroke", "padding"})
_PADDING_KEYS = frozenset({"x", "y"})
_ALIGNMENTS = frozenset({"left", "center", "right"})
_VERTICAL_ALIGNMENTS = frozenset({"top", "center", "bottom"})
_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_RGB_RE = re.compile(
    r"^(rgba?)\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})"
    r"(?:\s*,\s*([0-9]*\.?[0-9]+))?\s*\)$",
    re.IGNORECASE,
)

DEFAULT_LINE_HEIGHT = 1.2

__all__ = [
    "DEFAULT_LINE_HEIGHT",
    "StyleError",
    "parse_style",
    "resolve_color",
]


def _number(raw: object, label: str, *, positive: bool = False) -> float:
    """Validate a finite number."""
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise StyleError(f"{label} должен быть числом")
    value = float(raw)
    if not math.isfinite(value) or (positive and value <= 0):
        raise StyleError(
            f"{label} должен быть положительным числом" if positive else f"{label} некорректен"
        )
    return value


def _non_negative(raw: object, label: str) -> float:
    """Validate a finite non-negative number."""
    value = _number(raw, label)
    if value < 0:
        raise StyleError(f"{label} не может быть отрицательным")
    return value


def _alignment(raw: object, label: str) -> str:
    """Validate a horizontal text alignment."""
    if not isinstance(raw, str) or raw not in _ALIGNMENTS:
        raise StyleError(f"{label} должен быть left, center или right")
    return raw


def _vertical_alignment(raw: object, label: str) -> str:
    """Validate a vertical text alignment."""
    if not isinstance(raw, str) or raw not in _VERTICAL_ALIGNMENTS:
        raise StyleError(f"{label} должен быть top, center или bottom")
    return raw


def _reject_keys(mapping: Mapping[str, Any], allowed: frozenset[str], label: str) -> None:
    """Reject unknown keys of a style object."""
    unknown = sorted(str(key) for key in mapping if key not in allowed)
    if unknown:
        raise StyleError(f"{label}: неизвестные ключи {', '.join(unknown)}")


def _palette(raw: object) -> Mapping[str, Any]:
    """Validate the optional named colour palette."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise StyleError("style.colors должен быть словарём")
    if any(not isinstance(key, str) or not key.strip() for key in raw):
        raise StyleError("имена цветов должны быть непустыми строками")
    return dict(raw)


def _rgb_tuple(match: re.Match[str], label: str) -> tuple[int, int, int, int]:
    """Convert one literal ``rgb()`` or ``rgba()`` colour into RGBA."""
    channels = [int(match.group(index)) for index in (2, 3, 4)]
    if any(channel > 255 for channel in channels):
        raise StyleError(f"{label}: канал цвета вне 0..255")
    alpha_raw = match.group(5)
    if match.group(1).lower() == "rgb":
        if alpha_raw is not None:
            raise StyleError(f"{label}: rgb не принимает альфа-канал")
        return (channels[0], channels[1], channels[2], 255)
    if alpha_raw is None:
        return (channels[0], channels[1], channels[2], 255)
    alpha_number = float(alpha_raw)
    if "." in alpha_raw or alpha_number <= 1:
        alpha = int(round(alpha_number * 255))
    else:
        alpha = int(alpha_number)
    if not 0 <= alpha <= 255:
        raise StyleError(f"{label}: альфа-канал вне 0..255")
    return (channels[0], channels[1], channels[2], alpha)


def _color_tuple(value: object, label: str) -> tuple[int, int, int, int]:
    """Convert one literal colour value into RGBA."""
    if isinstance(value, str):
        if value == "transparent":
            return (0, 0, 0, 0)
        match = _RGB_RE.fullmatch(value)
        if match is not None:
            return _rgb_tuple(match, label)
        if not _HEX_RE.fullmatch(value):
            raise StyleError(f"{label}: неверный цвет {value!r}")
        digits = value[1:]
        if len(digits) in (3, 4):
            channels = [int(char * 2, 16) for char in digits]
        else:
            channels = [int(digits[index : index + 2], 16) for index in range(0, len(digits), 2)]
        if len(channels) == 3:
            channels.append(255)
        return (channels[0], channels[1], channels[2], channels[3])
    if isinstance(value, list | tuple) and len(value) in (3, 4):
        channels = []
        for item in value:
            if isinstance(item, bool) or not isinstance(item, int) or not 0 <= item <= 255:
                raise StyleError(f"{label}: канал цвета вне 0..255")
            channels.append(item)
        if len(channels) == 3:
            channels.append(255)
        return (channels[0], channels[1], channels[2], channels[3])
    raise StyleError(f"{label}: неверный формат цвета")


def resolve_color(raw: object, palette: Mapping[str, Any], label: str) -> tuple[int, int, int, int]:
    """Resolve a literal or named palette colour."""
    seen: set[str] = set()
    current = raw
    while isinstance(current, str) and current in palette:
        if current in seen:
            raise StyleError(f"{label}: циклическая ссылка на цвет {current!r}")
        seen.add(current)
        current = palette[current]
    return _color_tuple(current, label)


def _parse_stroke(
    raw: object,
    label: str,
    palette: Mapping[str, Any],
) -> OverlayStroke | None:
    """Parse an optional text outline: a width or a colour/width mapping."""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int | float | Mapping):
        raise StyleError(f"{label} должен быть числом или словарём")
    if not isinstance(raw, Mapping):
        return OverlayStroke(color="#000000", width=_number(raw, label, positive=True))
    _reject_keys(raw, _STROKE_KEYS, label)
    color = raw.get("color", "#000000")
    resolve_color(color, palette, f"{label}.color")
    width = _non_negative(raw.get("width", 0), f"{label}.width")
    scale = _non_negative(raw.get("scale", 0), f"{label}.scale")
    min_width = _non_negative(raw.get("min_width", 0), f"{label}.min_width")
    if width == 0 and scale == 0:
        raise StyleError(f"{label}: нужна ширина width или scale")
    return OverlayStroke(color=color, width=width, scale=scale, min_width=min_width)


def _parse_shadow(
    raw: object,
    label: str,
    palette: Mapping[str, Any],
) -> OverlayShadow | None:
    """Parse an optional text shadow offset, opacity and colour."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise StyleError(f"{label} должен быть словарём")
    _reject_keys(raw, _SHADOW_KEYS, label)
    dx = _number(raw.get("dx", 0), f"{label}.dx")
    dy = _number(raw.get("dy", 0), f"{label}.dy")
    alpha = raw.get("alpha", 255)
    if isinstance(alpha, bool) or not isinstance(alpha, int) or not 0 <= alpha <= 255:
        raise StyleError(f"{label}.alpha должен быть целым числом 0..255")
    color = raw.get("color", "#000000")
    resolve_color(color, palette, f"{label}.color")
    return OverlayShadow(dx=dx, dy=dy, alpha=alpha, color=color)


def _parse_padding(raw: object, label: str) -> tuple[float, float] | None:
    """Parse optional plate padding as one number, a pair or an ``x``/``y`` mapping."""
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        _reject_keys(raw, _PADDING_KEYS, label)
        pad_x = _non_negative(raw.get("x"), f"{label}.x")
        pad_y = _non_negative(raw.get("y"), f"{label}.y")
        return (pad_x, pad_y)
    if isinstance(raw, list | tuple) and len(raw) == 2:
        return (
            _non_negative(raw[0], f"{label}[0]"),
            _non_negative(raw[1], f"{label}[1]"),
        )
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        value = _non_negative(raw, label)
        return (value, value)
    raise StyleError(f"{label} должен быть числом, парой или словарём x/y")


def _parse_background(
    raw: object,
    label: str,
    palette: Mapping[str, Any],
) -> OverlayBackground | None:
    """Parse a block plate: a literal colour or a colour/radius/outline mapping."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        resolve_color(raw, palette, label)
        return OverlayBackground(color=raw)
    _reject_keys(raw, _BACKGROUND_KEYS, label)
    color = raw.get("color", raw.get("fill"))
    if color is None:
        raise StyleError(f"{label}: не задан цвет")
    resolve_color(color, palette, f"{label}.color")
    radius = _non_negative(raw.get("radius", 0), f"{label}.radius")
    outline = raw.get("outline")
    if outline is not None:
        resolve_color(outline, palette, f"{label}.outline")
    stroke = _non_negative(raw.get("stroke", 1 if outline is not None else 0), f"{label}.stroke")
    padding = _parse_padding(raw.get("padding"), f"{label}.padding")
    return OverlayBackground(
        color=color,
        radius=radius,
        outline=outline,
        stroke=stroke,
        padding=padding,
    )


def parse_style(raw: object) -> OverlayStyle:
    """Parse data-driven overlay style into validated DTOs."""
    if not isinstance(raw, Mapping):
        raise StyleError("style должен быть словарём")
    _reject_keys(raw, _STYLE_KEYS | LEGACY_CARD_KEYS, "style")
    legacy = _is_legacy_style(raw)
    font = raw.get("font")
    if (not isinstance(font, str) or not font.strip()) and not legacy:
        raise StyleError("style.font должен быть непустой строкой")
    if not isinstance(font, str) or not font.strip():
        font = ""
    palette = _palette(raw.get("colors"))
    line_height = _number(
        raw.get("line_height", DEFAULT_LINE_HEIGHT), "style.line_height", positive=True
    )
    emoji_font = raw.get("emoji_font")
    if emoji_font is not None and (not isinstance(emoji_font, str) or not emoji_font.strip()):
        raise StyleError("style.emoji_font должен быть непустой строкой")
    size_raw = raw.get("font_size", raw.get("size"))
    style_size = None if size_raw is None else _number(size_raw, "style.font_size", positive=True)
    style_color = raw.get("color", raw.get("text_color"))
    raw_blocks = raw.get("blocks")
    if raw_blocks is None and legacy:
        raw_blocks = []
    if not isinstance(raw_blocks, list) or (not raw_blocks and not legacy):
        raise StyleError("style.blocks должен быть непустым списком")
    blocks = tuple(
        _parse_block(entry, index, font, palette, style_size, style_color, line_height)
        for index, entry in enumerate(raw_blocks)
    )
    raw_decorations = raw.get("decorations", [])
    if not isinstance(raw_decorations, list):
        raise StyleError("style.decorations должен быть списком")
    decorations = tuple(
        _parse_decoration(entry, index, font, palette, style_size, style_color, line_height)
        for index, entry in enumerate(raw_decorations)
    )
    return OverlayStyle(
        font=font,
        palette=palette,
        blocks=blocks,
        decorations=decorations,
        color=style_color,
        font_size=style_size,
        line_height=line_height,
        emoji_font=emoji_font.strip() if isinstance(emoji_font, str) else None,
    )


def _block_geometry(raw: Mapping[str, Any], label: str) -> tuple[float, float, float, float]:
    """Validate the block rectangle."""
    x = _number(raw.get("x"), f"{label}.x")
    y = _number(raw.get("y"), f"{label}.y")
    width = _number(raw.get("width"), f"{label}.width", positive=True)
    height = _number(raw.get("height"), f"{label}.height", positive=True)
    if x < 0 or y < 0:
        raise StyleError(f"{label}: координаты не могут быть отрицательными")
    return x, y, width, height


def _block_sizes(
    raw: Mapping[str, Any], label: str, style_size: float | None
) -> tuple[float, float | None]:
    """Validate the block font size and its optional fit floor."""
    size_raw = raw.get("font_size", raw.get("size", style_size))
    if size_raw is None:
        raise StyleError(f"{label}: не задан размер шрифта")
    size = _number(size_raw, f"{label}.size", positive=True)
    min_size_raw = raw.get("min_size")
    min_size = (
        None if min_size_raw is None else _number(min_size_raw, f"{label}.min_size", positive=True)
    )
    if min_size is not None and min_size > size:
        raise StyleError(f"{label}.min_size не может быть больше size")
    return size, min_size


def _block_font_color(
    raw: Mapping[str, Any],
    label: str,
    default_font: str,
    palette: Mapping[str, Any],
    style_color: object,
) -> tuple[str, object]:
    """Validate the block font and text colour."""
    color = raw.get("color", style_color)
    if color is None:
        raise StyleError(f"{label}: не задан цвет текста")
    resolve_color(color, palette, f"{label}.color")
    font = raw.get("font", default_font)
    if not isinstance(font, str) or not font.strip():
        raise StyleError(f"{label}.font должен быть непустой строкой")
    return font, color


def _block_layout(
    raw: Mapping[str, Any],
    label: str,
    palette: Mapping[str, Any],
    default_line_height: float,
) -> tuple[str, str, float, OverlayStroke | None, OverlayShadow | None]:
    """Validate block alignment, line height, outline and shadow."""
    align = _alignment(raw.get("align", "left"), f"{label}.align")
    vertical_align = _vertical_alignment(
        raw.get("vertical_align", raw.get("valign", "center")), f"{label}.vertical_align"
    )
    line_height = _number(
        raw.get("line_height", default_line_height),
        f"{label}.line_height",
        positive=True,
    )
    stroke = _parse_stroke(raw.get("stroke"), f"{label}.stroke", palette)
    shadow = _parse_shadow(raw.get("shadow"), f"{label}.shadow", palette)
    return align, vertical_align, line_height, stroke, shadow


def _parse_block(
    raw: object,
    index: int,
    default_font: str,
    palette: Mapping[str, Any],
    style_size: float | None,
    style_color: object,
    default_line_height: float,
) -> OverlayBlock:
    """Parse one text block."""
    if not isinstance(raw, Mapping):
        raise StyleError(f"style.blocks[{index}] должен быть словарём")
    label = f"style.blocks[{index}]"
    _reject_keys(raw, _BLOCK_KEYS, label)
    x, y, width, height = _block_geometry(raw, label)
    size, min_size = _block_sizes(raw, label, style_size)
    template = raw.get("template", raw.get("text"))
    if not isinstance(template, str) or not template.strip():
        raise StyleError(f"{label}.template должен быть непустой строкой")
    font, color = _block_font_color(raw, label, default_font, palette, style_color)
    background = _parse_background(raw.get("background"), f"{label}.background", palette)
    align, vertical_align, line_height, stroke, shadow = _block_layout(
        raw, label, palette, default_line_height
    )
    return OverlayBlock(
        x=x,
        y=y,
        width=width,
        height=height,
        size=size,
        template=template,
        font=font,
        color=color,
        background=background,
        align=align,
        line_height=line_height,
        vertical_align=vertical_align,
        stroke=stroke,
        shadow=shadow,
        min_size=min_size,
    )


def _decoration_kind(raw: Mapping[str, Any], index: int) -> str:
    """Resolve and validate the primitive kind of one decoration."""
    explicit = raw.get("type", raw.get("kind"))
    if explicit is None:
        if "x1" in raw:
            return "line"
        if "template" in raw or "text" in raw:
            return "text"
        return "rect"
    aliases = {"rectangle": "rect", "circle": "ellipse", "footer": "text"}
    if not isinstance(explicit, str):
        raise StyleError(f"style.decorations[{index}].type должен быть строкой")
    kind = aliases.get(explicit, explicit)
    if kind not in {"rect", "line", "ellipse", "text"}:
        raise StyleError(f"style.decorations[{index}]: неизвестный тип {explicit!r}")
    return kind


def _decoration_geometry(
    raw: Mapping[str, Any],
    kind: str,
    label: str,
) -> tuple[float, float, float, float, float | None, float | None, float | None, float | None]:
    """Validate the box and optional line endpoints of a decoration."""
    x = _number(raw.get("x", 0), f"{label}.x")
    y = _number(raw.get("y", 0), f"{label}.y")
    width = _number(raw.get("width", 0), f"{label}.width")
    height = _number(raw.get("height", 0), f"{label}.height")
    x1 = y1 = x2 = y2 = None
    if kind == "line":
        if "x1" in raw or "y1" in raw or "x2" in raw or "y2" in raw:
            x1 = _number(raw.get("x1"), f"{label}.x1")
            y1 = _number(raw.get("y1"), f"{label}.y1")
            x2 = _number(raw.get("x2"), f"{label}.x2")
            y2 = _number(raw.get("y2"), f"{label}.y2")
        else:
            x1, y1, x2, y2 = x, y, x + width, y + height
    elif width <= 0 or height <= 0:
        raise StyleError(f"{label}: width и height должны быть > 0")
    return x, y, width, height, x1, y1, x2, y2


def _parse_text_decoration(
    raw: Mapping[str, Any],
    label: str,
    kind: str,
    box: tuple[float, float, float, float],
    *,
    default_font: str,
    palette: Mapping[str, Any],
    style_size: float | None,
    style_color: object,
    default_line_height: float,
) -> OverlayDecoration:
    """Parse a decorative text primitive or footer."""
    x, y, width, height = box
    template = raw.get("template", raw.get("text"))
    if not isinstance(template, str) or not template.strip():
        raise StyleError(f"{label}.template должен быть непустой строкой")
    size_raw = raw.get("font_size", raw.get("size", style_size))
    if size_raw is None:
        raise StyleError(f"{label}: не задан размер шрифта")
    size = _number(size_raw, f"{label}.size", positive=True)
    font = raw.get("font", default_font)
    if not isinstance(font, str) or not font.strip():
        raise StyleError(f"{label}.font должен быть непустой строкой")
    color = raw.get("color", raw.get("fill", style_color))
    if color is None:
        raise StyleError(f"{label}: не задан цвет")
    resolve_color(color, palette, f"{label}.color")
    return OverlayDecoration(
        kind=kind,
        x=x,
        y=y,
        width=width,
        height=height,
        color=color,
        template=template,
        size=size,
        font=font,
        align=_alignment(raw.get("align", "left"), f"{label}.align"),
        line_height=_number(
            raw.get("line_height", default_line_height),
            f"{label}.line_height",
            positive=True,
        ),
        text_stroke=_parse_stroke(raw.get("stroke"), f"{label}.stroke", palette),
        shadow=_parse_shadow(raw.get("shadow"), f"{label}.shadow", palette),
        vertical_align=_vertical_alignment(
            raw.get("vertical_align", raw.get("valign", "center")),
            f"{label}.vertical_align",
        ),
    )


def _parse_shape_decoration(
    raw: Mapping[str, Any],
    label: str,
    kind: str,
    geometry: tuple[
        float, float, float, float, float | None, float | None, float | None, float | None
    ],
    *,
    palette: Mapping[str, Any],
    style_color: object,
) -> OverlayDecoration:
    """Parse a rect, ellipse or line decoration."""
    x, y, width, height, x1, y1, x2, y2 = geometry
    color = raw.get("color", raw.get("fill", style_color))
    if color is None:
        raise StyleError(f"{label}: не задан цвет")
    resolve_color(color, palette, f"{label}.color")
    outline = raw.get("outline")
    if outline is not None:
        resolve_color(outline, palette, f"{label}.outline")
    stroke = _number(
        raw.get("stroke", raw.get("thickness", 1)),
        f"{label}.stroke",
        positive=True,
    )
    radius = _number(raw.get("radius", 0), f"{label}.radius")
    if radius < 0:
        raise StyleError(f"{label}.radius не может быть отрицательным")
    return OverlayDecoration(
        kind=kind,
        x=x,
        y=y,
        width=width,
        height=height,
        color=color,
        x1=x1,
        y1=y1,
        x2=x2,
        y2=y2,
        outline=outline,
        stroke=stroke,
        radius=radius,
    )


def _parse_decoration(
    raw: object,
    index: int,
    default_font: str,
    palette: Mapping[str, Any],
    style_size: float | None,
    style_color: object,
    default_line_height: float,
) -> OverlayDecoration:
    """Parse one decorative primitive or footer."""
    label = f"style.decorations[{index}]"
    if not isinstance(raw, Mapping):
        raise StyleError(f"{label} должен быть словарём")
    _reject_keys(raw, _DECORATION_KEYS, label)
    kind = _decoration_kind(raw, index)
    geometry = _decoration_geometry(raw, kind, label)
    if kind == "text":
        return _parse_text_decoration(
            raw,
            label,
            kind,
            geometry[:4],
            default_font=default_font,
            palette=palette,
            style_size=style_size,
            style_color=style_color,
            default_line_height=default_line_height,
        )
    return _parse_shape_decoration(
        raw,
        label,
        kind,
        geometry,
        palette=palette,
        style_color=style_color,
    )
