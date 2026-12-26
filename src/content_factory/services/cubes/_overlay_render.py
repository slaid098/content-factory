"""Style parsing, colour resolution and PIL rendering of the overlay cube."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from content_factory.exceptions.cubes import StyleError
from content_factory.schemas.cubes.overlay import (
    OverlayBackground,
    OverlayBlock,
    OverlayDecoration,
    OverlayShadow,
    OverlayStroke,
    OverlayStyle,
)
from content_factory.services.cubes._overlay_card import (
    LEGACY_CARD_KEYS,
    _is_legacy_style,
    parse_legacy_card,
    render_legacy_card,
)

_Font = ImageFont.FreeTypeFont | ImageFont.ImageFont
_FontFor = Callable[[str, float], _Font]
_EmojiFontFor = Callable[[float], _Font | None] | None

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
_EMOJI_RANGES = (
    "\U0001f000-\U0001faff"
    "\U00002600-\U000027bf"
    "\U00002b00-\U00002bff"
    "\U0000fe00-\U0000fe0f"
    "\U0000200d"
    "\U000020e3"
    "\U00002190-\U000021ff"
    "\U00003200-\U000032ff"
)
_EMOJI_RE = re.compile(f"([{_EMOJI_RANGES}]+)")
_PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")
DEFAULT_LINE_HEIGHT = 1.2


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
    _reject_keys(raw, _BLOCK_KEYS, f"style.blocks[{index}]")
    label = f"style.blocks[{index}]"
    x = _number(raw.get("x"), f"{label}.x")
    y = _number(raw.get("y"), f"{label}.y")
    width = _number(raw.get("width"), f"{label}.width", positive=True)
    height = _number(raw.get("height"), f"{label}.height", positive=True)
    if x < 0 or y < 0:
        raise StyleError(f"{label}: координаты не могут быть отрицательными")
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
    template = raw.get("template", raw.get("text"))
    if not isinstance(template, str) or not template.strip():
        raise StyleError(f"{label}.template должен быть непустой строкой")
    color = raw.get("color", style_color)
    if color is None:
        raise StyleError(f"{label}: не задан цвет текста")
    resolve_color(color, palette, f"{label}.color")
    background = _parse_background(raw.get("background"), f"{label}.background", palette)
    align = _alignment(raw.get("align", "left"), f"{label}.align")
    vertical_align = _vertical_alignment(
        raw.get("vertical_align", raw.get("valign", "center")), f"{label}.vertical_align"
    )
    font = raw.get("font", default_font)
    if not isinstance(font, str) or not font.strip():
        raise StyleError(f"{label}.font должен быть непустой строкой")
    line_height = _number(
        raw.get("line_height", default_line_height),
        f"{label}.line_height",
        positive=True,
    )
    stroke = _parse_stroke(raw.get("stroke"), f"{label}.stroke", palette)
    shadow = _parse_shadow(raw.get("shadow"), f"{label}.shadow", palette)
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


def render_template_text(template: str, values: Mapping[str, Any]) -> str:
    """Render ``{name}`` placeholders, rejecting missing or empty values."""
    pieces: list[str] = []
    pos = 0
    for match in _PLACEHOLDER_RE.finditer(template):
        pieces.append(template[pos : match.start()])
        name = match.group(1)
        if not name:
            raise StyleError("пустая подстановка в шаблоне")
        if "{" in template[match.start() + 1 : match.end()] or "}" in name:
            raise StyleError("некорректная подстановка в шаблоне")
        if name not in values:
            raise StyleError(f"нет значения {name!r} для шаблона")
        raw_value = values[name]
        value = str(raw_value) if raw_value is not None else ""
        if not value.strip():
            raise StyleError(f"пустое значение {name!r} для шаблона")
        pieces.append(value)
        pos = match.end()
    tail = template[pos:]
    if "{" in tail or "}" in tail:
        raise StyleError("незакрытая или лишняя скобка в шаблоне")
    pieces.append(tail)
    return "".join(pieces)


def _has_emoji(text: str) -> bool:
    """Return whether the text contains a character from an emoji range."""
    return _EMOJI_RE.search(text) is not None


def _text_runs(text: str) -> list[tuple[str, bool]]:
    """Split text into emoji and non-emoji runs."""
    runs: list[tuple[str, bool]] = []
    for part in _EMOJI_RE.split(text):
        if part:
            runs.append((part, _EMOJI_RE.fullmatch(part) is not None))
    return runs


def _emoji_font(
    emoji_font_for: _EmojiFontFor,
    size: float,
) -> _Font | None:
    """Resolve the optional emoji font, treating absence as a fallback."""
    if emoji_font_for is None:
        return None
    try:
        return emoji_font_for(size)
    except (OSError, ValueError, StyleError):
        return None


def _text_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: _Font,
    emoji_font: _Font | None = None,
) -> float:
    """Measure text, using the emoji font for emoji runs when present."""
    width = 0.0
    for part, is_emoji in _text_runs(text):
        current = emoji_font if is_emoji and emoji_font is not None else font
        width += draw.textlength(part, font=current)
    return width


def _draw_run(
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    text: str,
    font: _Font,
    fill: tuple[int, int, int, int],
    *,
    stroke_width: int = 0,
    stroke_fill: tuple[int, int, int, int] | None = None,
    embedded_color: bool = False,
) -> None:
    """Draw one text run, falling back when a font has no embedded colour."""
    kwargs: dict[str, Any] = {}
    if stroke_width > 0 and stroke_fill is not None:
        kwargs["stroke_width"] = stroke_width
        kwargs["stroke_fill"] = stroke_fill
    if embedded_color:
        try:
            draw.text(xy, text, font=font, fill=fill, embedded_color=True, **kwargs)
            return
        except (OSError, TypeError, ValueError):
            pass
    draw.text(xy, text, font=font, fill=fill, **kwargs)


def _draw_runs(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    font: _Font,
    emoji_font: _Font | None,
    fill: tuple[int, int, int, int],
    *,
    size: float,
    stroke: OverlayStroke | None,
    palette: Mapping[str, Any],
    silhouette: bool = False,
) -> None:
    """Draw a line run by run, switching to the emoji font for emoji."""
    stroke_width = 0
    stroke_fill: tuple[int, int, int, int] | None = None
    if stroke is not None and not silhouette:
        stroke_width = max(1, int(round(stroke.width_for(size))))
        stroke_fill = resolve_color(stroke.color, palette, "text.stroke.color")
    cursor = x
    for part, is_emoji in _text_runs(text):
        current = emoji_font if is_emoji and emoji_font is not None else font
        _draw_run(
            draw,
            (cursor, y),
            part,
            current,
            fill,
            stroke_width=stroke_width,
            stroke_fill=stroke_fill,
            embedded_color=is_emoji and emoji_font is not None and not silhouette,
        )
        cursor += draw.textlength(part, font=current)


def _draw_text_line(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    font: _Font,
    emoji_font: _Font | None,
    color: tuple[int, int, int, int],
    size: float,
    *,
    stroke: OverlayStroke | None,
    shadow: OverlayShadow | None,
    palette: Mapping[str, Any],
) -> None:
    """Draw one line with an optional shadow and outline."""
    if shadow is not None:
        shadow_color = resolve_color(shadow.color, palette, "text.shadow.color")
        _draw_runs(
            draw,
            x + shadow.dx,
            y + shadow.dy,
            text,
            font,
            emoji_font,
            (shadow_color[0], shadow_color[1], shadow_color[2], shadow.alpha),
            size=size,
            stroke=None,
            palette=palette,
            silhouette=True,
        )
    _draw_runs(
        draw,
        x,
        y,
        text,
        font,
        emoji_font,
        color,
        size=size,
        stroke=stroke,
        palette=palette,
    )


def _draw_background(
    draw: ImageDraw.ImageDraw,
    background: OverlayBackground,
    palette: Mapping[str, Any],
    box: tuple[float, float, float, float],
) -> None:
    """Draw a rectangular or rounded plate with an optional outline."""
    color = resolve_color(background.color, palette, "block.background.color")
    kwargs: dict[str, Any] = {"fill": color}
    if background.outline is not None and background.stroke > 0:
        kwargs["outline"] = resolve_color(background.outline, palette, "block.background.outline")
        kwargs["width"] = max(1, int(round(background.stroke)))
    if background.radius > 0:
        limit = min(abs(box[2] - box[0]), abs(box[3] - box[1])) / 2
        draw.rounded_rectangle(box, radius=min(background.radius, limit), **kwargs)
    else:
        draw.rectangle(box, **kwargs)


def render_layer(
    width: int,
    height: int,
    style: OverlayStyle,
    values: Mapping[str, Any],
    font_for: _FontFor,
    emoji_font_for: _EmojiFontFor = None,
) -> Image.Image:
    """Draw the transparent overlay layer of the configured canvas size."""
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    for decoration in style.decorations:
        _draw_decoration(draw, decoration, style.palette, values, font_for, emoji_font_for)
    for block in style.blocks:
        _draw_block(layer, draw, block, style.palette, values, font_for, emoji_font_for)
    return layer


def _fit_size(
    block: OverlayBlock,
    text: str,
    font_for: _FontFor,
    draw: ImageDraw.ImageDraw,
    emoji_font_for: _EmojiFontFor,
) -> float:
    """Shrink a fitted block from ``size`` down to ``min_size`` to fit its width."""
    if block.min_size is None:
        return block.size
    emoji_needed = _has_emoji(text)
    size = block.size
    while True:
        font = font_for(block.font, size)
        emoji_font = _emoji_font(emoji_font_for, size) if emoji_needed else None
        longest = max(
            (_text_width(draw, line, font, emoji_font) for line in (text.splitlines() or [text])),
            default=0.0,
        )
        if longest <= block.width or size <= block.min_size:
            return size
        size = max(block.min_size, size - 1.0)


def _draw_block(
    layer: Image.Image,
    draw: ImageDraw.ImageDraw,
    block: OverlayBlock,
    palette: Mapping[str, Any],
    values: Mapping[str, Any],
    font_for: _FontFor,
    emoji_font_for: _EmojiFontFor,
) -> None:
    """Draw one block, its plate and text on a local layer composed in order."""
    text = render_template_text(block.template, values)
    size = _fit_size(block, text, font_for, draw, emoji_font_for)
    font = font_for(block.font, size)
    emoji_font = _emoji_font(emoji_font_for, size) if _has_emoji(text) else None
    lines = _wrap_text(
        text,
        font,
        block.width,
        draw,
        emoji_font=emoji_font,
        hard_break=block.min_size is not None,
    )
    line_height = size * block.line_height
    padding = block.background.padding if block.background is not None else None
    plate_box: tuple[float, float, float, float] | None = None
    if padding is not None:
        text_width = max(
            (_text_width(draw, line, font, emoji_font) for line in lines),
            default=0.0,
        )
        text_height = len(lines) * line_height
        pad_x, pad_y = padding
        plate_width = text_width + 2 * pad_x
        plate_height = text_height + 2 * pad_y
        plate_left = block.x + (block.width - plate_width) / 2
        plate_top = block.y + block.height - plate_height
        plate_box = (plate_left, plate_top, plate_left + plate_width, plate_top + plate_height)
        text_box = (plate_left + pad_x, plate_top + pad_y, text_width, text_height)
    else:
        text_box = (block.x, block.y, block.width, block.height)
    block_layer = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    block_draw = ImageDraw.Draw(block_layer)
    if block.background is not None:
        background_box = (
            plate_box if plate_box is not None else (block.x, block.y, block.width, block.height)
        )
        _draw_background(block_draw, block.background, palette, background_box)
    _draw_lines(
        block_draw,
        lines,
        font,
        resolve_color(block.color, palette, "block.color"),
        *text_box,
        size,
        line_height,
        block.align,
        vertical_align=block.vertical_align,
        stroke=block.stroke,
        shadow=block.shadow,
        palette=palette,
        emoji_font=emoji_font,
    )
    layer.alpha_composite(block_layer)


def _draw_decoration(
    draw: ImageDraw.ImageDraw,
    decoration: OverlayDecoration,
    palette: Mapping[str, Any],
    values: Mapping[str, Any],
    font_for: _FontFor,
    emoji_font_for: _EmojiFontFor = None,
) -> None:
    """Draw one decorative primitive or footer."""
    color = resolve_color(decoration.color, palette, "decoration.color")
    box = [
        decoration.x,
        decoration.y,
        decoration.x + decoration.width,
        decoration.y + decoration.height,
    ]
    if decoration.kind == "rect":
        kwargs: dict[str, Any] = {"fill": color}
        if decoration.outline is not None:
            kwargs["outline"] = resolve_color(decoration.outline, palette, "decoration.outline")
            kwargs["width"] = max(1, int(round(decoration.stroke)))
        if decoration.radius > 0:
            draw.rounded_rectangle(box, radius=decoration.radius, **kwargs)
        else:
            draw.rectangle(box, **kwargs)
    elif decoration.kind == "ellipse":
        kwargs = {"fill": color}
        if decoration.outline is not None:
            kwargs["outline"] = resolve_color(decoration.outline, palette, "decoration.outline")
            kwargs["width"] = max(1, int(round(decoration.stroke)))
        draw.ellipse(box, **kwargs)
    elif decoration.kind == "line":
        assert decoration.x1 is not None and decoration.y1 is not None
        assert decoration.x2 is not None and decoration.y2 is not None
        draw.line(
            [decoration.x1, decoration.y1, decoration.x2, decoration.y2],
            fill=color,
            width=max(1, int(round(decoration.stroke))),
        )
    else:
        assert decoration.template is not None and decoration.size is not None
        font = font_for(decoration.font or "", decoration.size)
        text = render_template_text(decoration.template, values)
        emoji_font = _emoji_font(emoji_font_for, decoration.size) if _has_emoji(text) else None
        lines = _wrap_text(
            text,
            font,
            decoration.width,
            draw,
            emoji_font=emoji_font,
        )
        _draw_lines(
            draw,
            lines,
            font,
            color,
            decoration.x,
            decoration.y,
            decoration.width,
            decoration.height,
            decoration.size,
            decoration.size * decoration.line_height,
            decoration.align,
            vertical_align=decoration.vertical_align,
            stroke=decoration.text_stroke,
            shadow=decoration.shadow,
            palette=palette,
            emoji_font=emoji_font,
        )


def _break_word(
    word: str,
    font: _Font,
    max_width: float,
    draw: ImageDraw.ImageDraw,
    emoji_font: _Font | None,
) -> list[str]:
    """Split one overlong word into character chunks that fit the width."""
    chunks: list[str] = []
    current = ""
    for char in word:
        candidate = f"{current}{char}"
        if current and _text_width(draw, candidate, font, emoji_font) > max_width:
            chunks.append(current)
            current = char
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or [word]


def _wrap_text(
    text: str,
    font: _Font,
    max_width: float,
    draw: ImageDraw.ImageDraw,
    *,
    emoji_font: _Font | None = None,
    hard_break: bool = False,
) -> list[str]:
    """Wrap text by words, preserving explicit lines and optionally splitting words."""
    lines: list[str] = []
    for paragraph in text.splitlines() or [text]:
        words = paragraph.split()
        if not words:
            lines.append("")
            continue
        current = ""
        for word in words:
            candidate = f"{current} {word}" if current else word
            if current and _text_width(draw, candidate, font, emoji_font) > max_width:
                lines.append(current)
                current = ""
                candidate = word
            if not current and hard_break and _text_width(draw, word, font, emoji_font) > max_width:
                chunks = _break_word(word, font, max_width, draw, emoji_font)
                lines.extend(chunks[:-1])
                current = chunks[-1]
            else:
                current = candidate
        lines.append(current)
    return lines


def _draw_lines(
    draw: ImageDraw.ImageDraw,
    lines: list[str],
    font: _Font,
    color: tuple[int, int, int, int],
    x: float,
    y: float,
    width: float,
    height: float,
    size: float,
    line_height: float,
    align: str,
    *,
    vertical_align: str = "center",
    stroke: OverlayStroke | None = None,
    shadow: OverlayShadow | None = None,
    palette: Mapping[str, Any] | None = None,
    emoji_font: _Font | None = None,
) -> None:
    """Draw wrapped lines inside the rectangle with the requested alignment."""
    colors = palette or {}
    total = len(lines) * line_height
    if vertical_align == "bottom":
        top = y + height - total
    elif vertical_align == "top":
        top = y
    else:
        top = y + max(0.0, (height - total) / 2)
    for index, line in enumerate(lines):
        line_width = _text_width(draw, line, font, emoji_font)
        if align == "center":
            left = x + (width - line_width) / 2
        elif align == "right":
            left = x + width - line_width
        else:
            left = x
        _draw_text_line(
            draw,
            left,
            top + index * line_height,
            line,
            font,
            emoji_font,
            color,
            size,
            stroke=stroke,
            shadow=shadow,
            palette=colors,
        )


__all__ = [
    "DEFAULT_LINE_HEIGHT",
    "LEGACY_CARD_KEYS",
    "StyleError",
    "parse_legacy_card",
    "parse_style",
    "render_layer",
    "render_legacy_card",
    "render_template_text",
    "resolve_color",
]
