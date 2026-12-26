"""PIL rendering of the overlay cube: text, plates, shadows and emoji runs."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from loguru import logger
from PIL import Image, ImageDraw, ImageFont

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
    parse_legacy_card,
    render_legacy_card,
)
from content_factory.services.cubes._overlay_style import (
    DEFAULT_LINE_HEIGHT,
    StyleError,
    parse_style,
    resolve_color,
)

_Font = ImageFont.FreeTypeFont | ImageFont.ImageFont
_FontFor = Callable[[str, float], _Font]
_EmojiFontFor = Callable[[float], _Font | None] | None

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
        except (OSError, TypeError, ValueError) as ex:
            # Цветной шрифт не подошёл: явно сообщаем причину и рисуем без
            # embedded_color, чтобы эмодзи не пропали из кадра.
            logger.bind(error=str(ex), error_type=type(ex).__name__).warning(
                "overlay: шрифт не поддержал embedded_color, fallback без цвета"
            )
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


def _plate_geometry(
    block: OverlayBlock,
    lines: list[str],
    font: _Font,
    emoji_font: _Font | None,
    draw: ImageDraw.ImageDraw,
    line_height: float,
) -> tuple[tuple[float, float, float, float] | None, tuple[float, float, float, float]]:
    """Resolve plate and text boxes, hugging the text when padding is set."""
    padding = block.background.padding if block.background is not None else None
    if padding is None:
        return None, (block.x, block.y, block.width, block.height)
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
    return plate_box, text_box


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
    plate_box, text_box = _plate_geometry(block, lines, font, emoji_font, draw, line_height)
    block_layer = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    block_draw = ImageDraw.Draw(block_layer)
    if block.background is not None:
        background_box = plate_box or (block.x, block.y, block.width, block.height)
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


def _draw_rect_shape(
    draw: ImageDraw.ImageDraw,
    decoration: OverlayDecoration,
    palette: Mapping[str, Any],
    color: tuple[int, int, int, int],
    box: list[float],
) -> None:
    """Draw a rectangular decoration with optional outline and radius."""
    kwargs: dict[str, Any] = {"fill": color}
    if decoration.outline is not None:
        kwargs["outline"] = resolve_color(decoration.outline, palette, "decoration.outline")
        kwargs["width"] = max(1, int(round(decoration.stroke)))
    if decoration.radius > 0:
        draw.rounded_rectangle(box, radius=decoration.radius, **kwargs)
    else:
        draw.rectangle(box, **kwargs)


def _draw_ellipse_shape(
    draw: ImageDraw.ImageDraw,
    decoration: OverlayDecoration,
    palette: Mapping[str, Any],
    color: tuple[int, int, int, int],
    box: list[float],
) -> None:
    """Draw an ellipse decoration with optional outline."""
    kwargs: dict[str, Any] = {"fill": color}
    if decoration.outline is not None:
        kwargs["outline"] = resolve_color(decoration.outline, palette, "decoration.outline")
        kwargs["width"] = max(1, int(round(decoration.stroke)))
    draw.ellipse(box, **kwargs)


def _draw_line_shape(
    draw: ImageDraw.ImageDraw,
    decoration: OverlayDecoration,
    color: tuple[int, int, int, int],
) -> None:
    """Draw a line decoration from its endpoints."""
    assert decoration.x1 is not None and decoration.y1 is not None
    assert decoration.x2 is not None and decoration.y2 is not None
    draw.line(
        [decoration.x1, decoration.y1, decoration.x2, decoration.y2],
        fill=color,
        width=max(1, int(round(decoration.stroke))),
    )


def _draw_text_decoration(
    draw: ImageDraw.ImageDraw,
    decoration: OverlayDecoration,
    palette: Mapping[str, Any],
    values: Mapping[str, Any],
    font_for: _FontFor,
    emoji_font_for: _EmojiFontFor,
    color: tuple[int, int, int, int],
) -> None:
    """Draw a decorative text primitive or footer."""
    assert decoration.template is not None and decoration.size is not None
    font = font_for(decoration.font or "", decoration.size)
    text = render_template_text(decoration.template, values)
    emoji_font = _emoji_font(emoji_font_for, decoration.size) if _has_emoji(text) else None
    lines = _wrap_text(text, font, decoration.width, draw, emoji_font=emoji_font)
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
        _draw_rect_shape(draw, decoration, palette, color, box)
    elif decoration.kind == "ellipse":
        _draw_ellipse_shape(draw, decoration, palette, color, box)
    elif decoration.kind == "line":
        _draw_line_shape(draw, decoration, color)
    else:
        _draw_text_decoration(
            draw,
            decoration,
            palette,
            values,
            font_for,
            emoji_font_for,
            color,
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
