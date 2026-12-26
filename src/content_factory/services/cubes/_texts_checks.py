"""Deterministic checks of a dating text and its paraphrase.

The checks enforce the product invariant of the text bank: no forbidden
topics, exactly one call to write, 4-6 lines in the first person and at most
two emoji. They run on bank sources and on every paraphrased text, so a bad
model answer never reaches the stock.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.texts import TextChecks

_DEFAULT_FORBIDDEN = (
    "встреч",
    "встрет",
    "увидим",
    "увиде",
    "свидан",
    "замуж",
    "ребен",
    "ребён",
    "дети",
    "детей",
    "детям",
    "детях",
    "детки",
    "деток",
    "контакт",
    "ссылк",
    "юзернейм",
    "город",
    "москв",
    "петербург",
    "питер",
    "спб",
    "ленинград",
    "https",
    "http",
    "www.",
    "t.me",
    "telegram",
    "телеграм",
    "whatsapp",
    "ватсап",
    "вотсап",
    "viber",
    "вайбер",
    "instagram",
    "инстаграм",
    "вконтакте",
    "vk",
    "одноклассник",
    "tiktok",
    "тикток",
    "skype",
    "скайп",
    "discord",
    "дискорд",
    "signal",
    "tg",
    "тг",
    "@",
)
_DEFAULT_CALLS = ("напиши", "давай общаться")
_FIRST_PERSON = (
    "я",
    "мне",
    "меня",
    "мной",
    "мой",
    "моя",
    "моё",
    "мое",
    "мои",
    "моих",
    "моим",
    "моими",
)
_FIRST_PERSON_RE = re.compile(
    r"(?<!\w)(?:" + "|".join(re.escape(word) for word in _FIRST_PERSON) + r")(?!\w)"
)
_EMOJI_RE = re.compile(
    "[\U0001f000-\U0001faff\u2190-\u21ff\u2300-\u23ff\u2600-\u27bf\u2b00-\u2bff]"
)
_LOCATION_RE = re.compile(
    r"(?i:(?<!\w)(?:из|родом\s+из|живу\s+в|жил\s+в|жила\s+в|родился\s+в|"
    r"родилась\s+в|приехал[а]?\s+из|бываю\s+в|я\s+в)\s+)"
    r"[А-ЯЁ][а-яё-]+"
)
_NON_WORD_RE = re.compile(r"[^\w\s]+")
_CHECK_KEYS = frozenset(
    {"forbidden", "calls", "min_lines", "max_lines", "max_emoji", "first_person"}
)
_MIN_LINES_MAX = 20
_MAX_EMOJI_MAX = 10


def _text_list(raw: object, *, default: tuple[str, ...], label: str) -> tuple[str, ...]:
    """Validate a non-empty list of non-empty strings, deduplicated in order."""
    if raw is None:
        return default
    if not isinstance(raw, list | tuple) or not raw:
        raise CubePermanentError(f"{label} должен быть непустым списком строк")
    values: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            raise CubePermanentError(f"{label} должен содержать непустые строки")
        clean = entry.strip().lower()
        if clean not in values:
            values.append(clean)
    return tuple(values)


def _int_value(raw: object, *, default: int, low: int, high: int, label: str) -> int:
    """Validate an integer option inside the inclusive range."""
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise CubePermanentError(f"{label} должен быть целым числом")
    if not low <= raw <= high:
        raise CubePermanentError(f"{label} должен быть в диапазоне {low}..{high}")
    return raw


def parse_checks(raw: object) -> TextChecks:
    """Validate the ``checks`` block of the cube config."""
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise CubePermanentError("config.checks кубика texts должен быть словарём")
    unknown = sorted(str(key) for key in raw if key not in _CHECK_KEYS)
    if unknown:
        raise CubePermanentError(f"config.checks: неизвестные ключи {', '.join(unknown)}")
    min_lines = _int_value(
        raw.get("min_lines"),
        default=4,
        low=1,
        high=_MIN_LINES_MAX,
        label="config.checks.min_lines",
    )
    max_lines = _int_value(
        raw.get("max_lines"),
        default=6,
        low=1,
        high=_MIN_LINES_MAX,
        label="config.checks.max_lines",
    )
    if min_lines > max_lines:
        raise CubePermanentError("config.checks.min_lines больше max_lines")
    first_person = raw.get("first_person", True)
    if not isinstance(first_person, bool):
        raise CubePermanentError("config.checks.first_person должен быть bool")
    return TextChecks(
        forbidden=_text_list(
            raw.get("forbidden"),
            default=_DEFAULT_FORBIDDEN,
            label="config.checks.forbidden",
        ),
        calls=_text_list(raw.get("calls"), default=_DEFAULT_CALLS, label="config.checks.calls"),
        min_lines=min_lines,
        max_lines=max_lines,
        max_emoji=_int_value(
            raw.get("max_emoji"),
            default=2,
            low=0,
            high=_MAX_EMOJI_MAX,
            label="config.checks.max_emoji",
        ),
        first_person=first_person,
    )


def normalize_text(text: str) -> str:
    """Fold a text to the canonical form used by the anti-repeat comparison."""
    folded = text.lower().replace("ё", "е")
    return " ".join(_NON_WORD_RE.sub(" ", folded).split())


def _forbidden_hit(lowered: str, forbidden: tuple[str, ...]) -> str | None:
    """Return the first forbidden stem found at a word boundary."""
    for stem in forbidden:
        if re.search(r"(?<!\w)" + re.escape(stem), lowered):
            return stem
    return None


def _count_calls(lowered: str, calls: tuple[str, ...]) -> int:
    """Count the call-to-write phrases found in the text."""
    return sum(lowered.count(phrase) for phrase in calls)


def check_text(text: str, checks: TextChecks) -> str | None:
    """Return why *text* breaks the invariant, or ``None`` when it passes."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not checks.min_lines <= len(lines) <= checks.max_lines:
        return f"строк {len(lines)}, нужно {checks.min_lines}..{checks.max_lines}"
    lowered = text.lower()
    stem = _forbidden_hit(lowered, checks.forbidden)
    if stem is not None:
        return f"запрещённая тема {stem!r}"
    if _LOCATION_RE.search(text) is not None:
        return "упоминание города или географии"
    calls = _count_calls(lowered, checks.calls)
    if calls != 1:
        return f"призывов {calls}, нужен ровно один"
    emoji = len(_EMOJI_RE.findall(text))
    if emoji > checks.max_emoji:
        return f"эмодзи {emoji}, максимум {checks.max_emoji}"
    if checks.first_person and _FIRST_PERSON_RE.search(lowered) is None:
        return "нет первого лица"
    return None


__all__ = ["check_text", "normalize_text", "parse_checks"]
