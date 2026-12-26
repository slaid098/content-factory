"""Font lookup and emoji font discovery of the overlay cube."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from loguru import logger
from PIL import ImageFont

from content_factory.exceptions.cubes import StyleError
from content_factory.schemas.cubes.contract import CubeContext

_SYSTEM_FONT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SYSTEM_FONT_DIRS = (
    Path("/usr/share/fonts"),
    Path("/usr/local/share/fonts"),
    Path.home() / ".fonts",
    Path.home() / ".local/share/fonts",
)
_EMOJI_FONT_NAMES = (
    "NotoColorEmoji.ttf",
    "NotoEmoji-Regular.ttf",
    "AppleColorEmoji.ttf",
    "SegoeUIEmoji.ttf",
    "TwemojiMozilla.ttf",
    "Symbola.ttf",
    "DejaVuSans.ttf",
)


def _load_font(source: str | Path, size: float) -> ImageFont.FreeTypeFont:
    """Load a font by path or system name; tests replace this seam."""
    try:
        return ImageFont.truetype(str(source), max(1, int(round(size))))
    except (OSError, ValueError) as ex:
        raise StyleError(f"не удалось открыть шрифт {source}") from ex


def _font_candidate(root: Path, raw: str) -> Path | None:
    """Resolve a relative font name under one root, or ``None`` when unsafe."""
    try:
        candidate = (root / raw).resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None
    return candidate if candidate.is_relative_to(root) else None


@lru_cache(maxsize=64)
def _find_font_file(name: str) -> Path | None:
    """Find a font file by base name in the standard system font directories."""
    for root in _SYSTEM_FONT_DIRS:
        if not root.is_dir():
            continue
        try:
            candidates = root.rglob(name)
            for candidate in candidates:
                if candidate.is_file():
                    return candidate
        except OSError as ex:
            logger.bind(path=str(root), error=str(ex), error_type=type(ex).__name__).warning(
                "overlay: каталог шрифтов недоступен"
            )
    return None


def _font_source(raw: str, context: CubeContext) -> str | Path:
    """Resolve a font path inside allowed roots or a safe system font name."""
    if "\x00" in raw or not raw.strip():
        raise StyleError("некорректное имя шрифта")
    roots = (
        context.work_dir.resolve(strict=False),
        context.data_dir.resolve(strict=False),
    )
    is_path = "/" in raw or "\\" in raw or Path(raw).is_absolute()
    if not is_path:
        for root in roots:
            candidate = _font_candidate(root, raw)
            if candidate is not None and candidate.is_file():
                return candidate
        if not _SYSTEM_FONT_RE.fullmatch(raw) or raw in {".", ".."}:
            raise StyleError(f"небезопасное имя системного шрифта {raw!r}")
        system = _find_font_file(raw)
        if system is not None:
            return system
        return raw
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = context.work_dir / candidate
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as ex:
        raise StyleError(f"не удалось разрешить шрифт {raw!r}: {ex}") from ex
    if not any(resolved.is_relative_to(root) for root in roots):
        raise StyleError("шрифт находится вне разрешённых каталогов")
    if not resolved.is_file():
        raise StyleError(f"шрифт не найден: {raw}")
    return resolved


def _emoji_font_source(requested: str | None, context: CubeContext) -> str | Path | None:
    """Find an emoji font in work/data roots, then in system font directories."""
    if requested is not None:
        try:
            return _font_source(requested, context)
        except StyleError:
            return None
    for root in (
        context.work_dir.resolve(strict=False),
        context.data_dir.resolve(strict=False),
    ):
        for name in _EMOJI_FONT_NAMES:
            candidate = _font_candidate(root, name)
            if candidate is not None and candidate.is_file():
                return candidate
    for name in _EMOJI_FONT_NAMES:
        found = _find_font_file(name)
        if found is not None:
            return found
    return None


__all__ = [
    "_emoji_font_source",
    "_font_candidate",
    "_find_font_file",
    "_font_source",
    "_load_font",
]
