"""Legacy profile card style parsing and PIL rendering for the overlay cube."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from content_factory.exceptions.cubes import StyleError
from content_factory.schemas.cubes.overlay import LegacyCardStyle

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
_LEGACY_ONLY_KEYS = LEGACY_CARD_KEYS - frozenset({"size", "text_color"})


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


def _legacy_num(
    raw: Mapping[str, Any],
    key: str,
    default: float,
    *,
    positive: bool = False,
    non_negative: bool = False,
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


def _legacy_opt_num(
    raw: Mapping[str, Any],
    key: str,
    default: float | None,
    *,
    non_negative: bool = False,
) -> float | None:
    value = raw.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise StyleError(f"style.{key} должен быть числом")
    number = float(value)
    if non_negative and number < 0:
        raise StyleError(f"style.{key} должен быть >= 0")
    return number


def _legacy_flag(raw: Mapping[str, Any], key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise StyleError(f"style.{key} должен быть bool")
    return value


def _legacy_color(raw: Mapping[str, Any], key: str, default: str | None) -> str | None:
    value = raw.get(key, default)
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"#[0-9A-Fa-f]{6}", value):
        raise StyleError(f"style.{key} должен быть цветом #RRGGBB")
    return value


def _legacy_alpha(raw: Mapping[str, Any], key: str, default: int | None) -> int | None:
    value = raw.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 255:
        raise StyleError(f"style.{key} должен быть целым 0..255")
    return value


def _legacy_text(raw: Mapping[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if value is not None and not isinstance(value, str):
        raise StyleError(f"style.{key} должен быть строкой")
    return value or None


def parse_legacy_card(raw: Mapping[str, Any]) -> LegacyCardStyle | None:
    """Parse legacy profile card fields from a cube style mapping."""
    if not _is_legacy_style(raw):
        return None
    return LegacyCardStyle(
        size=_legacy_num(raw, "size", 0.06, positive=True),
        block1_y=_legacy_num(raw, "block1_y", 0.62),
        block2_y=_legacy_opt_num(raw, "block2_y", None),
        gap=_legacy_num(raw, "gap", 0.05, non_negative=True),
        hug_text=_legacy_flag(raw, "hug_text", False),
        keep_lines=_legacy_flag(raw, "keep_lines", False),
        max_text_width=_legacy_num(raw, "max_text_width", 0.86, positive=True),
        card_width=_legacy_opt_num(raw, "card_width", None, non_negative=True),
        text_pad_x=_legacy_num(raw, "text_pad_x", 0.04, non_negative=True),
        cta_scale=_legacy_num(raw, "cta_scale", 1.0, positive=True),
        cta_divider=_legacy_flag(raw, "cta_divider", False),
        merge_blocks=_legacy_flag(raw, "merge_blocks", False),
        text_color=_legacy_color(raw, "text_color", "#000000") or "#000000",
        text_bg_color=_legacy_color(raw, "text_bg_color", "#FFFFFF") or "#FFFFFF",
        text_bg_alpha=_legacy_alpha(raw, "text_bg_alpha", 255) or 0,
        block2_bg=_legacy_color(raw, "block2_bg", None),
        block2_text=_legacy_color(raw, "block2_text", None),
        block2_alpha=_legacy_alpha(raw, "block2_alpha", None),
        footer_text=_legacy_text(raw, "footer_text"),
        footer_note=_legacy_text(raw, "footer_note"),
        footer_size=_legacy_num(raw, "footer_size", 0.026, positive=True),
        footer_color=_legacy_color(raw, "footer_color", "#FFFFFF") or "#FFFFFF",
        footer_alpha=_legacy_alpha(raw, "footer_alpha", 170) or 0,
        footer_gap=_legacy_num(raw, "footer_gap", 0.014, non_negative=True),
        footer_accent=_legacy_color(raw, "footer_accent", None),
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


@dataclass(frozen=True, slots=True)
class _LegacyLayout:
    """Rendering context shared by the legacy card helpers."""

    width: int
    height: int
    legacy: LegacyCardStyle
    font_for: Callable[[str, float], ImageFont.FreeTypeFont | ImageFont.ImageFont]
    font_name: str

    def font_at(self, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        """Load the legacy font at *size* pixels."""
        return self.font_for(self.font_name, float(size))


def _legacy_pad_x(layout: _LegacyLayout) -> int:
    return int(layout.width * layout.legacy.text_pad_x)


def _legacy_geometry(layout: _LegacyLayout) -> tuple[int, int]:
    legacy = layout.legacy
    if legacy.card_width is not None:
        card_w = int(layout.width * legacy.card_width)
    else:
        card_w = layout.width - 2 * _legacy_pad_x(layout)
    return card_w, (layout.width - card_w) // 2


def _legacy_text_limit(layout: _LegacyLayout) -> int:
    legacy = layout.legacy
    if legacy.hug_text:
        return int(layout.width * legacy.max_text_width)
    card_w, _ = _legacy_geometry(layout)
    if legacy.card_width is not None:
        return max(1, card_w - 2 * _legacy_pad_x(layout))
    return max(1, min(int(layout.width * legacy.max_text_width), card_w))


def _legacy_colors(
    layout: _LegacyLayout,
    index: int,
) -> tuple[tuple[int, int, int, int], tuple[int, int, int]]:
    legacy = layout.legacy
    background = _legacy_rgba(legacy.text_bg_color, legacy.text_bg_alpha)
    color = _legacy_rgb(legacy.text_color)
    if index > 0:
        alpha = legacy.text_bg_alpha if legacy.block2_alpha is None else legacy.block2_alpha
        background = _legacy_rgba(legacy.block2_bg or legacy.text_bg_color, alpha)
        color = _legacy_rgb(legacy.block2_text or legacy.text_color)
    return background, color


def _legacy_card_top(layout: _LegacyLayout, card_height: int) -> int:
    top = int(layout.legacy.block1_y * layout.height - card_height / 2)
    return max(0, min(top, layout.height - card_height))


def _legacy_second_y(layout: _LegacyLayout) -> float:
    if layout.legacy.block2_y is not None:
        return layout.legacy.block2_y
    return layout.legacy.block1_y + layout.legacy.gap


def _legacy_make_box(
    layout: _LegacyLayout,
    index: int,
    lines: tuple[str, ...],
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    font_px: int,
    line_px: int,
    y_pct: float,
) -> _LegacyBox:
    legacy = layout.legacy
    background, color = _legacy_colors(layout, index)
    if legacy.hug_text:
        hug_pad_x = max(10, int(layout.width * _LEGACY_HUG_PAD_X))
        hug_pad_y = max(7, int(font_px * _LEGACY_HUG_PAD_Y))
        card_w = max(int(font.getlength(line)) for line in lines) + 2 * hug_pad_x
        card_w = min(card_w, layout.width)
        left = max(0, (layout.width - card_w) // 2)
        pad_y = hug_pad_y
    else:
        pad_y = font_px // 3
        card_w, left = _legacy_geometry(layout)
    card_h = line_px * len(lines) + 2 * pad_y
    top = int(y_pct * layout.height - card_h / 2)
    top = max(0, min(top, layout.height - card_h))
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


def _legacy_merged_boxes(
    layout: _LegacyLayout,
    blocks: Sequence[Sequence[str]],
    base_px: int,
) -> tuple[_LegacyBox, ...]:
    legacy = layout.legacy
    cta_raw = blocks[-1] if len(blocks) > 1 else ()
    main_raw = tuple(line for block in (blocks[:-1] if cta_raw else blocks) for line in block)
    limit = _legacy_text_limit(layout)
    lines = _legacy_wrap(main_raw, layout.font_at(base_px), limit)
    cta_px = int(base_px * legacy.cta_scale)
    cta_lines = _legacy_wrap(cta_raw, layout.font_at(cta_px), limit)
    line_px = _legacy_line_height(legacy, base_px)
    cta_line_px = _legacy_cta_line_height(base_px, legacy.cta_scale)
    divider = bool(cta_lines and legacy.cta_divider)
    pad_y = base_px // 3
    card_h = line_px * len(lines) + cta_line_px * len(cta_lines) + 2 * pad_y
    if divider:
        card_h += 2 * _LEGACY_CTA_DIVIDER_GAP + 1
    card_w, left = _legacy_geometry(layout)
    background, color = _legacy_colors(layout, 0)
    box = _LegacyBox(
        lines=lines,
        font_px=base_px,
        line_px=line_px,
        left=left,
        top=_legacy_card_top(layout, card_h),
        width=card_w,
        height=card_h,
        background=background,
        color=color,
        cta_lines=cta_lines,
        cta_font_px=cta_px,
        cta_line_px=cta_line_px,
        cta_color=_legacy_colors(layout, 1)[1] if cta_lines else None,
        divider=divider,
    )
    return _legacy_fit_stack((box,), layout.height)


def _legacy_block_box(
    layout: _LegacyLayout,
    built: Sequence[_LegacyBox],
    index: int,
    block: Sequence[str],
    font_px: int,
    limit: int,
) -> _LegacyBox | None:
    legacy = layout.legacy
    number = len(built) if legacy.hug_text else index
    is_cta = number > 0
    block_px = int(font_px * legacy.cta_scale) if is_cta else font_px
    line_px = (
        _legacy_cta_line_height(font_px, legacy.cta_scale)
        if is_cta
        else _legacy_line_height(legacy, font_px)
    )
    font = layout.font_at(block_px)
    lines = (
        _legacy_wrap_each(block, font, limit)
        if legacy.keep_lines
        else _legacy_wrap(block, font, limit)
    )
    if not lines:
        return None
    y_pct = legacy.block1_y if number == 0 else _legacy_second_y(layout)
    box = _legacy_make_box(layout, number, lines, font, block_px, line_px, y_pct)
    if legacy.hug_text and built:
        top = built[-1].top + built[-1].height + int(legacy.gap * layout.height)
        box = replace(box, top=top)
    return box


def _legacy_boxes(
    layout: _LegacyLayout,
    blocks: Sequence[Sequence[str]],
    base_px: int,
) -> tuple[_LegacyBox, ...]:
    legacy = layout.legacy
    limit = _legacy_text_limit(layout)
    font_px = base_px
    if legacy.keep_lines:
        font_px = _legacy_fit_font_px(legacy, blocks, font_px, limit, layout.font_at)
    built: list[_LegacyBox] = []
    for index, block in enumerate(blocks):
        box = _legacy_block_box(layout, built, index, block, font_px, limit)
        if box is not None:
            built.append(box)
    if legacy.hug_text or legacy.card_width is not None:
        return _legacy_fit_stack(built, layout.height)
    return tuple(built)


def _legacy_draw_divider(
    draw: ImageDraw.ImageDraw,
    layout: _LegacyLayout,
    box: _LegacyBox,
    y: int,
) -> int:
    draw.line(
        [
            (box.left + _LEGACY_CTA_DIVIDER_INSET, y),
            (box.left + box.width - _LEGACY_CTA_DIVIDER_INSET, y),
        ],
        fill=(*_legacy_rgb(layout.legacy.text_color), _LEGACY_CTA_DIVIDER_ALPHA),
        width=1,
    )
    return y + 1 + _LEGACY_CTA_DIVIDER_GAP


def _legacy_draw_cta(
    draw: ImageDraw.ImageDraw,
    box: _LegacyBox,
    y: int,
    font_at: Callable[[int], ImageFont.FreeTypeFont | ImageFont.ImageFont],
) -> int:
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
    return y


def _legacy_draw_box(
    draw: ImageDraw.ImageDraw,
    layout: _LegacyLayout,
    box: _LegacyBox,
    radius: int,
) -> None:
    draw.rounded_rectangle(
        [box.left, box.top, box.left + box.width, box.top + box.height],
        radius=radius,
        fill=box.background,
    )
    main_h = box.line_px * len(box.lines)
    cta_h = box.cta_line_px * len(box.cta_lines)
    divider_h = 2 * _LEGACY_CTA_DIVIDER_GAP + 1 if box.divider else 0
    y = box.top + (box.height - main_h - divider_h - cta_h) // 2
    main_font = layout.font_at(box.font_px)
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
        y = _legacy_draw_divider(draw, layout, box, y + _LEGACY_CTA_DIVIDER_GAP)
    if box.cta_lines:
        _legacy_draw_cta(draw, box, y, layout.font_at)


def _legacy_tracked(
    draw: ImageDraw.ImageDraw,
    center: int,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    top: int,
    fill: tuple[int, int, int, int],
    px: int,
) -> None:
    tracking = max(1, int(px * _LEGACY_FOOTER_TRACKING))
    widths = [font.getlength(char) for char in text]
    total = sum(widths) + tracking * max(0, len(text) - 1)
    x = center - total / 2
    for char, char_w in zip(text, widths, strict=True):
        draw.text((x, top), char, font=font, fill=fill)
        x += char_w + tracking


def _legacy_draw_footer(
    draw: ImageDraw.ImageDraw,
    layout: _LegacyLayout,
    footer: _LegacyFooter,
) -> None:
    center = layout.width // 2
    y = footer.top
    half = int(layout.width * _LEGACY_FOOTER_DIVIDER) // 2
    draw.rectangle([center - half, y, center + half, y + 1], fill=footer.accent)
    y += 2 + footer.divider_gap
    _legacy_tracked(
        draw,
        center,
        footer.text,
        layout.font_at(footer.font_px),
        y,
        footer.color,
        footer.font_px,
    )
    if footer.note:
        y += _legacy_footer_line(footer.font_px) + footer.line_gap
        _legacy_tracked(
            draw,
            center,
            footer.note,
            layout.font_at(footer.note_px),
            y,
            footer.note_color,
            footer.note_px,
        )


def render_legacy_card(
    width: int,
    height: int,
    legacy: LegacyCardStyle,
    blocks: Sequence[Sequence[str]],
    font_for: Callable[[str, float], ImageFont.FreeTypeFont | ImageFont.ImageFont],
    font_name: str = "",
) -> Image.Image:
    """Render the legacy profile card (geometry, blocks, CTA and footer)."""
    draw_image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(draw_image)
    layout_blocks = [tuple(line for line in block if line.strip()) for block in blocks]
    layout_blocks = [block for block in layout_blocks if block]
    if not layout_blocks:
        return draw_image
    layout = _LegacyLayout(width, height, legacy, font_for, font_name)
    floor = _LEGACY_MIN_HUG_FONT_PX if legacy.hug_text else _LEGACY_FULL_WIDTH_MIN_FONT_PX
    base_px = max(floor, int(width * legacy.size))
    if legacy.merge_blocks:
        boxes = _legacy_merged_boxes(layout, layout_blocks, base_px)
    else:
        boxes = _legacy_boxes(layout, layout_blocks, base_px)
    boxes, footer = _legacy_with_footer(width, height, legacy, boxes)
    radius = _LEGACY_HUG_RADIUS if legacy.hug_text else _LEGACY_BOX_RADIUS
    for box in boxes:
        _legacy_draw_box(draw, layout, box, radius)
    if footer is not None:
        _legacy_draw_footer(draw, layout, footer)
    return draw_image
