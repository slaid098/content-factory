"""Style parsing, colour resolution and PIL rendering of the overlay cube."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from content_factory.exceptions.cubes import StyleError
from content_factory.schemas.cubes.overlay import (
    LegacyCardStyle,
    OverlayBlock,
    OverlayDecoration,
    OverlayStyle,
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


_LEGACY_MIN_HUG_FONT_PX = 12
_LEGACY_FULL_WIDTH_MIN_FONT_PX = 20
_LEGACY_LINE_HEIGHT = 1.28
_LEGACY_BOX_RADIUS = 18
_LEGACY_HUG_PAD_X = 0.028
_LEGACY_HUG_PAD_Y = 0.42
_LEGACY_HUG_LINE_HEIGHT = 1.25
_LEGACY_HUG_RADIUS = 10
_LEGACY_CTA_DIVIDER_INSET = 14
_LEGACY_CTA_DIVIDER_GAP = 6
_LEGACY_CTA_DIVIDER_ALPHA = 60
_LEGACY_FOOTER_SAFE_BOTTOM = 0.85
_LEGACY_FOOTER_NOTE_SCALE = 0.78
_LEGACY_FOOTER_NOTE_ALPHA = 0.62
_LEGACY_FOOTER_LINE_HEIGHT = 1.3
_LEGACY_FOOTER_TRACKING = 0.07
_LEGACY_FOOTER_DIVIDER = 0.055
_LEGACY_FOOTER_TOP_MARGIN = 0.05
_LEGACY_MIN_FOOTER_FONT_PX = 14

LEGACY_CARD_KEYS = frozenset(
    {
        "size",
        "block1_y",
        "block2_y",
        "gap",
        "hug_text",
        "keep_lines",
        "max_text_width",
        "card_width",
        "text_pad_x",
        "cta_scale",
        "cta_divider",
        "merge_blocks",
        "text_color",
        "text_bg_color",
        "text_bg_alpha",
        "block2_bg",
        "block2_text",
        "block2_alpha",
        "footer_text",
        "footer_note",
        "footer_size",
        "footer_color",
        "footer_alpha",
        "footer_gap",
        "footer_accent",
    }
)
_LEGACY_ONLY_KEYS = LEGACY_CARD_KEYS - _STYLE_KEYS


def _is_legacy_style(raw: Mapping[str, Any]) -> bool:
    """Return True when the style mapping requests the legacy card renderer.

    Shared keys ``size`` and ``text_color`` belong to modern blocks too, so
    they trigger the legacy card only when no modern blocks/decorations are
    declared. A dedicated legacy key always triggers it.
    """
    if any(key in raw for key in _LEGACY_ONLY_KEYS):
        return True
    if "blocks" in raw or "decorations" in raw:
        return False
    return any(key in raw for key in LEGACY_CARD_KEYS)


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


def parse_legacy_card(raw: Mapping[str, Any]) -> LegacyCardStyle | None:
    """Parse legacy profile card fields from a cube style mapping."""
    if not _is_legacy_style(raw):
        return None

    def num(
        key: str, default: float, *, positive: bool = False, non_negative: bool = False
    ) -> float:
        value = raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise StyleError(f"style.{key} должен быть числом")
        number = float(value)
        if positive and number <= 0:
            raise StyleError(f"style.{key} должен быть > 0")
        if non_negative and number < 0:
            raise StyleError(f"style.{key} должен быть >= 0")
        return number

    def opt_num(key: str, default: float | None, *, non_negative: bool = False) -> float | None:
        value = raw.get(key, default)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise StyleError(f"style.{key} должен быть числом")
        number = float(value)
        if non_negative and number < 0:
            raise StyleError(f"style.{key} должен быть >= 0")
        return number

    def flag(key: str, default: bool) -> bool:
        value = raw.get(key, default)
        if not isinstance(value, bool):
            raise StyleError(f"style.{key} должен быть bool")
        return value

    def color(key: str, default: str | None) -> str | None:
        value = raw.get(key, default)
        if value is None:
            return None
        if not isinstance(value, str) or not re.fullmatch(r"#[0-9A-Fa-f]{6}", value):
            raise StyleError(f"style.{key} должен быть цветом #RRGGBB")
        return value

    def alpha(key: str, default: int | None) -> int | None:
        value = raw.get(key, default)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 255:
            raise StyleError(f"style.{key} должен быть целым 0..255")
        return value

    footer_text = raw.get("footer_text")
    if footer_text is not None and not isinstance(footer_text, str):
        raise StyleError("style.footer_text должен быть строкой")
    footer_note = raw.get("footer_note")
    if footer_note is not None and not isinstance(footer_note, str):
        raise StyleError("style.footer_note должен быть строкой")
    block2_text = raw.get("block2_text")
    if block2_text is not None and not isinstance(block2_text, str):
        raise StyleError("style.block2_text должен быть строкой")
    return LegacyCardStyle(
        size=num("size", 0.06, positive=True),
        block1_y=num("block1_y", 0.62),
        block2_y=opt_num("block2_y", None),
        gap=num("gap", 0.05, non_negative=True),
        hug_text=flag("hug_text", False),
        keep_lines=flag("keep_lines", False),
        max_text_width=num("max_text_width", 0.86, positive=True),
        card_width=opt_num("card_width", None, non_negative=True),
        text_pad_x=num("text_pad_x", 0.04, non_negative=True),
        cta_scale=num("cta_scale", 1.0, positive=True),
        cta_divider=flag("cta_divider", False),
        merge_blocks=flag("merge_blocks", False),
        text_color=color("text_color", "#000000") or "#000000",
        text_bg_color=color("text_bg_color", "#FFFFFF") or "#FFFFFF",
        text_bg_alpha=alpha("text_bg_alpha", 255) or 0,
        block2_bg=color("block2_bg", None),
        block2_text=color("block2_text", None),
        block2_alpha=alpha("block2_alpha", None),
        footer_text=footer_text or None,
        footer_note=footer_note or None,
        footer_size=num("footer_size", 0.026, positive=True),
        footer_color=color("footer_color", "#FFFFFF") or "#FFFFFF",
        footer_alpha=alpha("footer_alpha", 170) or 0,
        footer_gap=num("footer_gap", 0.014, non_negative=True),
        footer_accent=color("footer_accent", None),
    )


@dataclass(frozen=True, slots=True)
class _LegacyBox:
    """One layout box of the legacy card renderer."""

    lines: tuple[str, ...]
    font_px: int
    line_px: int
    left: int
    top: int
    width: int
    height: int
    background: tuple[int, int, int, int]
    color: tuple[int, int, int]
    cta_lines: tuple[str, ...] = ()
    cta_font_px: int = 0
    cta_line_px: int = 0
    cta_color: tuple[int, int, int] | None = None
    divider: bool = False


@dataclass(frozen=True, slots=True)
class _LegacyFooter:
    """Legacy footer placement and colours."""

    text: str
    note: str
    font_px: int
    note_px: int
    divider_gap: int
    line_gap: int
    top: int
    height: int
    color: tuple[int, int, int, int]
    note_color: tuple[int, int, int, int]
    accent: tuple[int, int, int, int]


def _legacy_rgba(value: str, alpha: int) -> tuple[int, int, int, int]:
    cleaned = value.lstrip("#")
    r, g, b = int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16)
    return (r, g, b, max(0, min(255, alpha)))


def _legacy_rgb(value: str) -> tuple[int, int, int]:
    cleaned = value.lstrip("#")
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def _legacy_line_height(legacy: LegacyCardStyle, font_px: int) -> int:
    ratio = _LEGACY_HUG_LINE_HEIGHT if legacy.hug_text else _LEGACY_LINE_HEIGHT
    return int(font_px * ratio)


def _legacy_cta_line_height(font_px: int, scale: float) -> int:
    return int(font_px * scale * _LEGACY_LINE_HEIGHT)


def _legacy_chunks(
    word: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    """Split one overlong word into pieces that fit ``max_width``."""
    chunks: list[str] = []
    chunk = ""
    for char in word:
        candidate = chunk + char
        if chunk and font.getlength(candidate) > max_width:
            chunks.append(chunk)
            chunk = char
        else:
            chunk = candidate
    if chunk:
        chunks.append(chunk)
    return chunks


def _legacy_wrap(
    lines: Sequence[str],
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> tuple[str, ...]:
    """Wrap the paragraph of one legacy block by words."""
    words = " ".join(lines).split()
    wrapped: list[str] = []
    current = ""
    for word in words:
        if font.getlength(word) > max_width:
            if current:
                wrapped.append(current)
                current = ""
            wrapped.extend(_legacy_chunks(word, font, max_width))
        elif not current:
            current = word
        elif font.getlength(f"{current} {word}") <= max_width:
            current = f"{current} {word}"
        else:
            wrapped.append(current)
            current = word
    if current:
        wrapped.append(current)
    return tuple(wrapped)


def _legacy_wrap_each(
    lines: Sequence[str],
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> tuple[str, ...]:
    """Wrap each declared legacy line on its own."""
    wrapped: list[str] = []
    for line in lines:
        if line.strip():
            wrapped.extend(_legacy_wrap((line,), font, max_width))
    return tuple(wrapped)


def _legacy_fit_font_px(
    legacy: LegacyCardStyle,
    blocks: Sequence[Sequence[str]],
    font_px: int,
    max_width: int,
    font_at: Callable[[int], ImageFont.FreeTypeFont | ImageFont.ImageFont],
) -> int:
    """Return the largest font that keeps every declared line on one line."""
    if not blocks:
        return font_px
    floor = _LEGACY_MIN_HUG_FONT_PX if legacy.hug_text else _LEGACY_FULL_WIDTH_MIN_FONT_PX
    fitted = font_px
    while fitted > floor and not _legacy_lines_fit(legacy, blocks, fitted, max_width, font_at):
        fitted -= 1
    return fitted


def _legacy_lines_fit(
    legacy: LegacyCardStyle,
    blocks: Sequence[Sequence[str]],
    font_px: int,
    max_width: int,
    font_at: Callable[[int], ImageFont.FreeTypeFont | ImageFont.ImageFont],
) -> bool:
    scale = legacy.cta_scale
    for position, lines in enumerate(blocks):
        size = int(font_px * scale) if position else font_px
        font = font_at(size)
        for line in lines:
            if font.getlength(line.strip()) > max_width:
                return False
    return True


def _legacy_fit_stack(
    boxes: Sequence[_LegacyBox],
    frame_height: int,
) -> tuple[_LegacyBox, ...]:
    """Move a card stack up so every card ends inside the frame."""
    if not boxes:
        return tuple(boxes)
    bottom = max(box.top + box.height for box in boxes)
    if bottom <= frame_height:
        return tuple(boxes)
    shift = bottom - frame_height
    shifted = tuple(replace(box, top=box.top - shift) for box in boxes)
    if any(box.top < 0 or box.top + box.height > frame_height for box in shifted):
        raise StyleError(
            "legacy-карточка не помещается в кадр: "
            f"нижняя кромка {bottom} при высоте {frame_height}"
        )
    return shifted


def _legacy_footer_line(font_px: int) -> int:
    return int(font_px * _LEGACY_FOOTER_LINE_HEIGHT)


def _legacy_footer(
    width: int,
    height: int,
    legacy: LegacyCardStyle,
    boxes: Sequence[_LegacyBox],
) -> _LegacyFooter | None:
    text = (legacy.footer_text or "").strip()
    if not text or not boxes:
        return None
    note = (legacy.footer_note or "").strip()
    font_px = max(_LEGACY_MIN_FOOTER_FONT_PX, int(width * legacy.footer_size))
    note_px = max(10, int(font_px * _LEGACY_FOOTER_NOTE_SCALE)) if note else 0
    divider_gap = max(6, font_px // 2)
    line_gap = max(4, font_px // 5)
    footer_height = 2 + divider_gap + _legacy_footer_line(font_px)
    if note:
        footer_height += line_gap + _legacy_footer_line(note_px)
    top = boxes[-1].top + boxes[-1].height + int(legacy.footer_gap * height)
    return _LegacyFooter(
        text=text,
        note=note,
        font_px=font_px,
        note_px=note_px,
        divider_gap=divider_gap,
        line_gap=line_gap,
        top=top,
        height=footer_height,
        color=_legacy_rgba(legacy.footer_color, legacy.footer_alpha),
        note_color=_legacy_rgba(
            legacy.footer_color, int(legacy.footer_alpha * _LEGACY_FOOTER_NOTE_ALPHA)
        ),
        accent=_legacy_rgba(legacy.footer_accent or legacy.text_bg_color, 255),
    )


def _legacy_with_footer(
    width: int,
    height: int,
    legacy: LegacyCardStyle,
    boxes: tuple[_LegacyBox, ...],
) -> tuple[tuple[_LegacyBox, ...], _LegacyFooter | None]:
    footer = _legacy_footer(width, height, legacy, boxes)
    if footer is None:
        return boxes, None
    limit = int(height * _LEGACY_FOOTER_SAFE_BOTTOM)
    overflow = footer.top + footer.height - limit
    if overflow <= 0:
        return boxes, footer
    if boxes[0].top - overflow < int(height * _LEGACY_FOOTER_TOP_MARGIN):
        return boxes, None
    shifted = tuple(replace(box, top=box.top - overflow) for box in boxes)
    return shifted, replace(footer, top=footer.top - overflow)


def render_legacy_card(
    width: int,
    height: int,
    legacy: LegacyCardStyle,
    blocks: Sequence[Sequence[str]],
    font_for: Callable[[str, float], ImageFont.FreeTypeFont | ImageFont.ImageFont],
    font_name: str = "",
) -> Image.Image:
    """Render the legacy profile card (geometry, blocks, CTA and footer)."""
    image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    layout = [tuple(line for line in block if line.strip()) for block in blocks]
    layout = [block for block in layout if block]
    if not layout:
        return image

    def font_at(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        return font_for(font_name, float(size))

    def pad_x() -> int:
        return int(width * legacy.text_pad_x)

    def geometry() -> tuple[int, int]:
        if legacy.card_width is not None:
            card_w = int(width * legacy.card_width)
        else:
            card_w = width - 2 * pad_x()
        return card_w, (width - card_w) // 2

    def text_limit() -> int:
        if legacy.hug_text:
            return int(width * legacy.max_text_width)
        card_w, _ = geometry()
        if legacy.card_width is not None:
            return max(1, card_w - 2 * pad_x())
        return max(1, min(int(width * legacy.max_text_width), card_w))

    def colors(index: int) -> tuple[tuple[int, int, int, int], tuple[int, int, int]]:
        background = _legacy_rgba(legacy.text_bg_color, legacy.text_bg_alpha)
        color = _legacy_rgb(legacy.text_color)
        if index > 0:
            alpha = legacy.text_bg_alpha if legacy.block2_alpha is None else legacy.block2_alpha
            background = _legacy_rgba(legacy.block2_bg or legacy.text_bg_color, alpha)
            color = _legacy_rgb(legacy.block2_text or legacy.text_color)
        return background, color

    def card_top(card_height: int) -> int:
        top = int(legacy.block1_y * height - card_height / 2)
        return max(0, min(top, height - card_height))

    def second_y() -> float:
        if legacy.block2_y is not None:
            return legacy.block2_y
        return legacy.block1_y + legacy.gap

    def make_box(
        index: int,
        lines: tuple[str, ...],
        font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
        font_px: int,
        line_px: int,
        y_pct: float,
    ) -> _LegacyBox:
        background, color = colors(index)
        if legacy.hug_text:
            hug_pad_x = max(10, int(width * _LEGACY_HUG_PAD_X))
            hug_pad_y = max(7, int(font_px * _LEGACY_HUG_PAD_Y))
            card_w = max(int(font.getlength(line)) for line in lines) + 2 * hug_pad_x
            card_w = min(card_w, width)
            left = max(0, (width - card_w) // 2)
            pad_y = hug_pad_y
        else:
            pad_y = font_px // 3
            card_w, left = geometry()
        card_h = line_px * len(lines) + 2 * pad_y
        top = int(y_pct * height - card_h / 2)
        top = max(0, min(top, height - card_h))
        return _LegacyBox(
            lines=lines,
            font_px=font_px,
            line_px=line_px,
            left=left,
            top=top,
            width=card_w,
            height=card_h,
            background=background,
            color=color,
        )

    floor = _LEGACY_MIN_HUG_FONT_PX if legacy.hug_text else _LEGACY_FULL_WIDTH_MIN_FONT_PX
    base_px = max(floor, int(width * legacy.size))
    if legacy.merge_blocks:
        cta_raw = layout[-1] if len(layout) > 1 else ()
        main_raw = tuple(line for block in (layout[:-1] if cta_raw else layout) for line in block)
        main_font = font_at(base_px)
        limit = text_limit()
        lines = _legacy_wrap(main_raw, main_font, limit)
        cta_px = int(base_px * legacy.cta_scale)
        cta_font = font_at(cta_px)
        cta_lines = _legacy_wrap(cta_raw, cta_font, limit)
        line_px = _legacy_line_height(legacy, base_px)
        cta_line_px = _legacy_cta_line_height(base_px, legacy.cta_scale)
        divider = bool(cta_lines and legacy.cta_divider)
        pad_y = base_px // 3
        card_h = line_px * len(lines) + cta_line_px * len(cta_lines) + 2 * pad_y
        if divider:
            card_h += 2 * _LEGACY_CTA_DIVIDER_GAP + 1
        card_w, left = geometry()
        background, color = colors(0)
        boxes = _legacy_fit_stack(
            (
                _LegacyBox(
                    lines=lines,
                    font_px=base_px,
                    line_px=line_px,
                    left=left,
                    top=card_top(card_h),
                    width=card_w,
                    height=card_h,
                    background=background,
                    color=color,
                    cta_lines=cta_lines,
                    cta_font_px=cta_px,
                    cta_line_px=cta_line_px,
                    cta_color=colors(1)[1] if cta_lines else None,
                    divider=divider,
                ),
            ),
            height,
        )
    else:
        limit = text_limit()
        font_px = base_px
        if legacy.keep_lines:
            font_px = _legacy_fit_font_px(legacy, layout, font_px, limit, font_at)
        built: list[_LegacyBox] = []
        for index, block in enumerate(layout):
            number = len(built) if legacy.hug_text else index
            is_cta = number > 0
            block_px = int(font_px * legacy.cta_scale) if is_cta else font_px
            line_px = (
                _legacy_cta_line_height(font_px, legacy.cta_scale)
                if is_cta
                else _legacy_line_height(legacy, font_px)
            )
            font = font_at(block_px)
            lines = (
                _legacy_wrap_each(block, font, limit)
                if legacy.keep_lines
                else _legacy_wrap(block, font, limit)
            )
            if not lines:
                continue
            y_pct = legacy.block1_y if number == 0 else second_y()
            box = make_box(number, lines, font, block_px, line_px, y_pct)
            if legacy.hug_text and built:
                box = replace(box, top=built[-1].top + built[-1].height + int(legacy.gap * height))
            built.append(box)
        stacked = legacy.hug_text or legacy.card_width is not None
        boxes = _legacy_fit_stack(built, height) if stacked else tuple(built)
    boxes, footer = _legacy_with_footer(width, height, legacy, boxes)
    radius = _LEGACY_HUG_RADIUS if legacy.hug_text else _LEGACY_BOX_RADIUS
    for box in boxes:
        draw.rounded_rectangle(
            [box.left, box.top, box.left + box.width, box.top + box.height],
            radius=radius,
            fill=box.background,
        )
        main_h = box.line_px * len(box.lines)
        cta_h = box.cta_line_px * len(box.cta_lines)
        divider_h = 2 * _LEGACY_CTA_DIVIDER_GAP + 1 if box.divider else 0
        y = box.top + (box.height - main_h - divider_h - cta_h) // 2
        main_font = font_at(box.font_px)
        for line in box.lines:
            text_width = draw.textlength(line, font=main_font)
            draw.text(
                (box.left + (box.width - text_width) / 2, y),
                line,
                font=main_font,
                fill=box.color,
            )
            y += box.line_px
        if box.divider:
            y += _LEGACY_CTA_DIVIDER_GAP
            draw.line(
                [
                    (box.left + _LEGACY_CTA_DIVIDER_INSET, y),
                    (box.left + box.width - _LEGACY_CTA_DIVIDER_INSET, y),
                ],
                fill=(*_legacy_rgb(legacy.text_color), _LEGACY_CTA_DIVIDER_ALPHA),
                width=1,
            )
            y += 1 + _LEGACY_CTA_DIVIDER_GAP
        if box.cta_lines:
            cta_font = font_at(box.cta_font_px)
            for line in box.cta_lines:
                text_width = draw.textlength(line, font=cta_font)
                draw.text(
                    (box.left + (box.width - text_width) / 2, y),
                    line,
                    font=cta_font,
                    fill=box.cta_color or box.color,
                )
                y += box.cta_line_px
    if footer is not None:
        center = width // 2
        y = footer.top
        half = int(width * _LEGACY_FOOTER_DIVIDER) // 2
        draw.rectangle([center - half, y, center + half, y + 1], fill=footer.accent)
        y += 2 + footer.divider_gap
        footer_font = font_at(footer.font_px)

        def tracked(
            text: str, font: Any, top: int, fill: tuple[int, int, int, int], px: int
        ) -> None:
            tracking = max(1, int(px * _LEGACY_FOOTER_TRACKING))
            widths = [font.getlength(char) for char in text]
            total = sum(widths) + tracking * max(0, len(text) - 1)
            x = center - total / 2
            for char, char_w in zip(text, widths, strict=True):
                draw.text((x, top), char, font=font, fill=fill)
                x += char_w + tracking

        tracked(footer.text, footer_font, y, footer.color, footer.font_px)
        if footer.note:
            y += _legacy_footer_line(footer.font_px) + footer.line_gap
            tracked(
                footer.note,
                font_at(footer.note_px),
                y,
                footer.note_color,
                footer.note_px,
            )
    return image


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
