"""Deterministic procedural background rendering for the ``background`` cube."""

from __future__ import annotations

import math
import random
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter

_DEFAULT_GRAIN = 0.10
_MIN_SIZE = 2
_MAX_SIZE = 8192
_STYLE_KEYS = frozenset({"name", "top", "bottom", "glow", "accent", "grain"})


@dataclass(frozen=True, slots=True)
class _Palette:
    """Colours of one background style."""

    top: str
    bottom: str
    glow: str
    accent: str


@dataclass(frozen=True, slots=True)
class _BackgroundStyle:
    """Validated built-in style with palette overrides and grain."""

    name: str
    palette: _Palette
    grain: float


_STYLES: Mapping[str, _Palette] = {
    "night_glass": _Palette(
        top="#05070D",
        bottom="#170A12",
        glow="#B3122E",
        accent="#D9A15A",
    ),
    "velvet": _Palette(
        top="#10050A",
        bottom="#2A0A14",
        glow="#7A1028",
        accent="#C9A86A",
    ),
    "graphite": _Palette(
        top="#0E1013",
        bottom="#1E2026",
        glow="#6E7480",
        accent="#C9A86A",
    ),
}


def parse_style(raw: object) -> _BackgroundStyle:
    """Parse a style name or mapping into a validated background style."""
    if isinstance(raw, str):
        name = raw.strip().lower()
        return _style_from(name, {})
    if not isinstance(raw, Mapping):
        raise ValueError("config.style должен быть строкой или словарём")
    unknown = sorted(str(key) for key in raw if key not in _STYLE_KEYS)
    if unknown:
        raise ValueError(f"config.style: неизвестные ключи {', '.join(unknown)}")
    raw_name = raw.get("name")
    if not isinstance(raw_name, str):
        raise ValueError("config.style.name должен быть строкой")
    return _style_from(raw_name.strip().lower(), raw)


def _style_from(name: str, raw: Mapping[Any, Any]) -> _BackgroundStyle:
    """Build one style from a built-in base and optional overrides."""
    if name not in _STYLES:
        allowed = ", ".join(sorted(_STYLES))
        raise ValueError(f"неизвестный style фона {name!r}: допустимы {allowed}")
    base = _STYLES[name]
    palette = _Palette(
        top=_colour(raw, "top", base.top),
        bottom=_colour(raw, "bottom", base.bottom),
        glow=_colour(raw, "glow", base.glow),
        accent=_colour(raw, "accent", base.accent),
    )
    return _BackgroundStyle(name=name, palette=palette, grain=_grain_amount(raw))


def _colour(raw: Mapping[Any, Any], key: str, default: str) -> str:
    """Return one ``#RRGGBB`` override or the default."""
    value = raw.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(f"цвет {key} должен быть строкой #RRGGBB")
    candidate = value.strip()
    cleaned = candidate.lstrip("#")
    if len(cleaned) != 6 or any(char not in "0123456789abcdefABCDEF" for char in cleaned):
        raise ValueError(f"неверный цвет {key}={value!r}")
    return candidate


def _grain_amount(raw: Mapping[Any, Any]) -> float:
    """Return grain strength clamped to ``0..1``."""
    value = raw.get("grain")
    if value is None:
        return _DEFAULT_GRAIN
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError("grain должен быть числом")
    try:
        number = float(value)
    except ValueError as ex:
        raise ValueError("grain должен быть числом") from ex
    if not math.isfinite(number):
        raise ValueError("grain должен быть конечным числом")
    return max(0.0, min(1.0, number))


def render_background(
    width: int,
    height: int,
    style: _BackgroundStyle,
    seed: int,
) -> Image.Image:
    """Draw one deterministic procedural background of ``width`` x ``height``."""
    if not _MIN_SIZE <= width <= _MAX_SIZE or not _MIN_SIZE <= height <= _MAX_SIZE:
        raise ValueError(f"недопустимый размер фона {width}x{height}")
    palette = style.palette
    if palette.top == palette.bottom == palette.glow == palette.accent and style.grain <= 0:
        return Image.new("RGB", (width, height), _rgb(palette.top))
    rng = random.Random(seed)  # noqa: S311 - deterministic picture, not secrets
    image = _gradient(width, height, palette.top, palette.bottom)
    if style.name == "night_glass":
        image = _night_glass(image, palette, rng)
    elif style.name == "velvet":
        image = _velvet(image, palette, rng)
    else:
        image = _graphite(image, palette, rng)
    image = _vignette(image, 0.55 if style.name != "graphite" else 0.65)
    return _grain(image, style.grain, rng).convert("RGB")


def _gradient(width: int, height: int, top: str, bottom: str) -> Image.Image:
    """Return a vertical gradient between two colours."""
    mask = Image.linear_gradient("L").resize((width, height))
    upper = Image.new("RGB", (width, height), _rgb(top))
    lower = Image.new("RGB", (width, height), _rgb(bottom))
    return Image.composite(lower, upper, mask)


def _night_glass(image: Image.Image, palette: _Palette, rng: random.Random) -> Image.Image:
    """Add blurred red lights, bokeh and rain streaks to the night glass."""
    width, height = image.size
    glow = _rgb(palette.glow)
    accent = _rgb(palette.accent)
    _glow(image, (width * 0.68, height * 0.36), width * 0.62, glow, 130)
    _glow(image, (width * 0.22, height * 0.72), width * 0.48, (28, 54, 96), 80)
    for _ in range(42):
        center = (rng.uniform(0, width), rng.uniform(0, height))
        radius = rng.uniform(width * 0.005, width * 0.025)
        colour = glow if rng.random() < 0.6 else accent
        _glow(image, center, radius, colour, rng.randint(24, 86))
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    for _ in range(150):
        x = rng.uniform(-0.1 * width, 1.1 * width)
        y = rng.uniform(0, height)
        length = rng.uniform(height * 0.03, height * 0.12)
        draw.line(
            (x, y, x + length * 0.12, y + length),
            fill=(176, 196, 224, rng.randint(8, 28)),
            width=1,
        )
    overlay = overlay.filter(ImageFilter.GaussianBlur(0.8))
    return Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")


def _velvet(image: Image.Image, palette: _Palette, rng: random.Random) -> Image.Image:
    """Add soft crimson folds to the velvet backdrop."""
    width, height = image.size
    glow = _rgb(palette.glow)
    _glow(image, (width * 0.5, height * 0.42), width * 0.7, glow, 110)
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    phase = rng.uniform(0, math.tau)
    bands = rng.choice((4, 5, 6))
    for x in range(0, width, 3):
        wave = math.sin((x / width) * math.tau * bands + phase) * 0.5 + 0.5
        dark = int(18 + 42 * (1.0 - wave))
        draw.line((x, 0, x, height), fill=(*glow, dark), width=3)
    overlay = overlay.filter(ImageFilter.GaussianBlur(width * 0.012))
    return Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")


def _graphite(image: Image.Image, palette: _Palette, rng: random.Random) -> Image.Image:
    """Add a cool light band and fine scratches to the graphite backdrop."""
    width, height = image.size
    _glow(image, (width * 0.3, height * 0.3), width * 0.55, _rgb(palette.glow), 70)
    _glow(image, (width * 0.78, height * 0.72), width * 0.5, (120, 126, 138), 45)
    band = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(band)
    draw.polygon(
        [
            (0, height * 0.18),
            (width, height * 0.02),
            (width, height * 0.34),
            (0, height * 0.5),
        ],
        fill=(210, 214, 222, 18),
    )
    band = band.filter(ImageFilter.GaussianBlur(width * 0.04))
    image = Image.alpha_composite(image.convert("RGBA"), band).convert("RGB")
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    for _ in range(120):
        x = rng.uniform(0, width)
        y = rng.uniform(0, height)
        length = rng.uniform(height * 0.01, height * 0.05)
        draw.line(
            (x, y, x + length * 0.35, y - length),
            fill=(220, 224, 230, rng.randint(5, 18)),
            width=1,
        )
    return Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")


def _glow(
    image: Image.Image,
    center: tuple[float, float],
    radius: float,
    colour: tuple[int, int, int],
    alpha: int,
) -> None:
    """Paste one soft radial glow or bokeh circle onto *image*."""
    size = max(2, int(radius * 2))
    mask = _radial_mask(size, alpha)
    layer = Image.new("RGB", (size, size), colour)
    image.paste(layer, (int(center[0] - size / 2), int(center[1] - size / 2)), mask)


def _radial_mask(size: int, alpha: int) -> Image.Image:
    """Return a soft round mask that is zero at every border pixel."""
    mask = Image.new("L", (size, size), 0)
    inset = min(max(1, int(size * 0.2)), max(0, (size - 1) // 2))
    ImageDraw.Draw(mask).ellipse((inset, inset, size - 1 - inset, size - 1 - inset), fill=alpha)
    return mask.filter(ImageFilter.GaussianBlur(size * 0.08))


def _vignette(image: Image.Image, strength: float) -> Image.Image:
    """Darken the edges with a soft elliptical mask."""
    width, height = image.size
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).ellipse(
        (-width * 0.15, -height * 0.1, width * 1.15, height * 1.1), fill=255
    )
    mask = mask.filter(ImageFilter.GaussianBlur(width * 0.18))
    black = Image.new("RGB", (width, height), (0, 0, 0))
    darkened = Image.composite(image, black, mask)
    return Image.blend(image, darkened, strength)


def _grain(image: Image.Image, amount: float, rng: random.Random) -> Image.Image:
    """Add fine deterministic grain to *image*."""
    if amount <= 0:
        return image
    width, height = image.size
    small = (max(1, width // 2), max(1, height // 2))
    noise = Image.frombytes("L", small, rng.randbytes(small[0] * small[1]))
    noise = noise.resize((width, height), Image.Resampling.BILINEAR)
    noisy = ImageChops.add(image, Image.merge("RGB", (noise, noise, noise)), offset=-128)
    return Image.blend(image, noisy, min(1.0, amount))


def _rgb(value: str) -> tuple[int, int, int]:
    """Convert a validated ``#RRGGBB`` colour to a tuple."""
    cleaned = value.lstrip("#")
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


__all__ = ["_BackgroundStyle", "parse_style", "render_background"]
