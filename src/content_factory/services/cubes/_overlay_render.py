"""Style parsing, colour resolution and PIL rendering of the overlay cube."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from content_factory.exceptions.cubes import StyleError
from content_factory.schemas.cubes.overlay import (
    OverlayBlock,
    OverlayDecoration,
    OverlayStyle,
)
from content_factory.services.cubes._overlay_card import (
    LEGACY_CARD_KEYS,
    _is_legacy_style,
    parse_legacy_card,
    render_legacy_card,
)

_STYLE_KEYS = frozenset(
    {
        "font",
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
        "template",
        "text",
        "color",
        "background",
        "align",
        "font",
        "line_height",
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
        "size",
        "font_size",
        "template",
        "text",
        "align",
        "font",
        "line_height",
        "radius",
    }
)
_ALIGNMENTS = frozenset({"left", "center", "right"})
_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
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


def _alignment(raw: object, label: str) -> str:
    """Validate a horizontal text alignment."""
    if not isinstance(raw, str) or raw not in _ALIGNMENTS:
        raise StyleError(f"{label} должен быть left, center или right")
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


def _color_tuple(value: object, label: str) -> tuple[int, int, int, int]:
    """Convert one literal colour value into RGBA."""
    if isinstance(value, str):
        if value == "transparent":
            return (0, 0, 0, 0)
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
    template = raw.get("template", raw.get("text"))
    if not isinstance(template, str) or not template.strip():
        raise StyleError(f"{label}.template должен быть непустой строкой")
    color = raw.get("color", style_color)
    if color is None:
        raise StyleError(f"{label}: не задан цвет текста")
    resolve_color(color, palette, f"{label}.color")
    background = raw.get("background")
    if background is not None:
        resolve_color(background, palette, f"{label}.background")
    align = _alignment(raw.get("align", "left"), f"{label}.align")
    font = raw.get("font", default_font)
    if not isinstance(font, str) or not font.strip():
        raise StyleError(f"{label}.font должен быть непустой строкой")
    line_height = _number(
        raw.get("line_height", default_line_height),
        f"{label}.line_height",
        positive=True,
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


def render_layer(
    width: int,
    height: int,
    style: OverlayStyle,
    values: Mapping[str, Any],
    font_for: Callable[[str, float], ImageFont.FreeTypeFont | ImageFont.ImageFont],
) -> Image.Image:
    """Draw the transparent overlay layer of the configured canvas size."""
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    for decoration in style.decorations:
        _draw_decoration(draw, decoration, style.palette, values, font_for)
    for block in style.blocks:
        text = render_template_text(block.template, values)
        font = font_for(block.font, block.size)
        if block.background is not None:
            draw.rectangle(
                [block.x, block.y, block.x + block.width, block.y + block.height],
                fill=resolve_color(block.background, style.palette, "block.background"),
            )
        lines = _wrap_text(text, font, block.width, draw)
        _draw_lines(
            draw,
            lines,
            font,
            resolve_color(block.color, style.palette, "block.color"),
            block.x,
            block.y,
            block.width,
            block.height,
            block.size * block.line_height,
            block.align,
        )
    return layer


def _draw_decoration(
    draw: ImageDraw.ImageDraw,
    decoration: OverlayDecoration,
    palette: Mapping[str, Any],
    values: Mapping[str, Any],
    font_for: Callable[[str, float], ImageFont.FreeTypeFont | ImageFont.ImageFont],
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
        lines = _wrap_text(text, font, decoration.width, draw)
        _draw_lines(
            draw,
            lines,
            font,
            color,
            decoration.x,
            decoration.y,
            decoration.width,
            decoration.height,
            decoration.size * decoration.line_height,
            decoration.align,
        )


def _wrap_text(
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: float,
    draw: ImageDraw.ImageDraw,
) -> list[str]:
    """Wrap text by words so every line fits the block width."""
    lines: list[str] = []
    for paragraph in text.splitlines() or [text]:
        words = paragraph.split()
        if not words:
            lines.append("")
            continue
        current = ""
        for word in words:
            candidate = word if not current else f"{current} {word}"
            if draw.textlength(candidate, font=font) <= max_width or not current:
                current = candidate
            else:
                lines.append(current)
                current = word
        lines.append(current)
    return lines


def _draw_lines(
    draw: ImageDraw.ImageDraw,
    lines: list[str],
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    color: tuple[int, int, int, int],
    x: float,
    y: float,
    width: float,
    height: float,
    line_height: float,
    align: str,
) -> None:
    """Draw wrapped lines inside the rectangle with the requested alignment."""
    total = len(lines) * line_height
    top = y + max(0.0, (height - total) / 2)
    for index, line in enumerate(lines):
        line_width = draw.textlength(line, font=font)
        if align == "center":
            left = x + (width - line_width) / 2
        elif align == "right":
            left = x + width - line_width
        else:
            left = x
        draw.text((left, top + index * line_height), line, font=font, fill=color)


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
