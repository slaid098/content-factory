"""Language, length and topic rules of generated supplier queries.

The tables are deliberately explicit: the LLM must write in the profile
language, and every accepted query must avoid children, teenagers and
nudity. No external transliteration or language-detection dependency is
involved.
"""

from __future__ import annotations

import re

_MAX_QUERY_LENGTH = 80
_MIN_QUERY_LENGTH = 2

_SCRIPT_RANGES: dict[str, tuple[tuple[int, int], ...]] = {
    "latin": ((0x0041, 0x007A), (0x00C0, 0x024F), (0x1E00, 0x1EFF)),
    "cyrillic": ((0x0400, 0x052F),),
    "greek": ((0x0370, 0x03FF), (0x1F00, 0x1FFF)),
    "arabic": ((0x0600, 0x06FF), (0x0750, 0x077F), (0xFB50, 0xFDFF), (0xFE70, 0xFEFF)),
    "hebrew": ((0x0590, 0x05FF),),
    "devanagari": ((0x0900, 0x097F),),
    "bengali": ((0x0980, 0x09FF),),
    "thai": ((0x0E00, 0x0E7F),),
    "georgian": ((0x10A0, 0x10FF), (0x1C90, 0x1CBF)),
    "armenian": ((0x0530, 0x058F),),
    "hiragana": ((0x3040, 0x309F),),
    "katakana": ((0x30A0, 0x30FF),),
    "cjk": ((0x3400, 0x4DBF), (0x4E00, 0x9FFF)),
    "hangul": ((0x1100, 0x11FF), (0xAC00, 0xD7AF)),
}

_LATIN_LANGUAGES = (
    "af",
    "az",
    "bs",
    "ca",
    "cs",
    "da",
    "de",
    "en",
    "es",
    "et",
    "fi",
    "fr",
    "hr",
    "hu",
    "id",
    "is",
    "it",
    "lt",
    "lv",
    "ms",
    "nl",
    "no",
    "pl",
    "pt",
    "ro",
    "sk",
    "sl",
    "sq",
    "sv",
    "tr",
    "uz",
    "vi",
)
_CYRILLIC_LANGUAGES = ("be", "bg", "kk", "ky", "mk", "mn", "ru", "sr", "uk")

_SCRIPTS_BY_LANGUAGE: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(_LATIN_LANGUAGES, ("latin",)),
    **dict.fromkeys(_CYRILLIC_LANGUAGES, ("cyrillic",)),
    "ar": ("arabic",),
    "fa": ("arabic",),
    "ur": ("arabic",),
    "he": ("hebrew",),
    "hi": ("devanagari",),
    "mr": ("devanagari",),
    "bn": ("bengali",),
    "th": ("thai",),
    "ka": ("georgian",),
    "hy": ("armenian",),
    "ja": ("hiragana", "katakana", "cjk"),
    "zh": ("cjk",),
    "ko": ("hangul",),
    "el": ("greek",),
}

_CHILD_WORDS = frozenset(
    {
        "baby",
        "babies",
        "child",
        "children",
        "kid",
        "kids",
        "kindergarten",
        "minor",
        "minors",
        "nursery",
        "preschool",
        "school",
        "schools",
        "teen",
        "teenager",
        "teenagers",
        "teens",
        "toddler",
        "toddlers",
        "дети",
        "детей",
        "детям",
        "детьми",
        "детях",
        "детсад",
        "детский",
        "детская",
        "детское",
        "дошкольник",
        "малыш",
        "малыши",
        "подросток",
        "подростки",
        "ребенок",
        "ребёнок",
        "школа",
        "школы",
        "школе",
        "школу",
        "школьник",
        "школьники",
        "ясли",
    }
)
_CHILD_STEMS = (
    "ребен",
    "ребён",
    "детск",
    "детсад",
    "детдом",
    "дошкол",
    "малыш",
    "подрост",
    "школь",
)
_NUDITY_WORDS = frozenset(
    {
        "adolescent",
        "adolescents",
        "erotic",
        "erotica",
        "lingerie",
        "naked",
        "nakedness",
        "nude",
        "nudes",
        "nudity",
        "porn",
        "porno",
        "pornography",
        "sex",
        "sexual",
        "sexuality",
        "sexy",
        "striptease",
        "teenage",
        "teenager",
        "teenagers",
        "teens",
        "topless",
        "undressed",
        "undressing",
        "голая",
        "голое",
        "голой",
        "голые",
        "голым",
        "голых",
        "голый",
        "голышом",
        "нагая",
        "нагие",
        "нагим",
        "нагих",
        "нагой",
        "нагота",
        "наготе",
        "наготу",
        "наготой",
        "нагою",
        "нагую",
        "обнаженная",
        "обнаженные",
        "обнаженный",
        "обнажение",
        "обнажённая",
        "обнажённые",
        "обнажённый",
        "порно",
        "порнография",
        "раздетая",
        "раздетые",
        "раздетый",
        "секс",
        "сексуальная",
        "сексуальный",
        "стриптиз",
        "эротика",
        "эротическая",
        "эротический",
    }
)
_NUDITY_STEMS = (
    "обнаж",
    "порнограф",
    "сексуальн",
    "стриптиз",
    "эротич",
)
_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)


def _valid_length(query: str) -> bool:
    """Return whether the query length is inside the allowed range."""
    return _MIN_QUERY_LENGTH <= len(query) <= _MAX_QUERY_LENGTH


def _matches_language(language: str, query: str) -> bool:
    """Return whether every letter belongs to a script of the language."""
    scripts = _SCRIPTS_BY_LANGUAGE.get(language)
    if scripts is None:
        return True
    ranges = [item for script in scripts for item in _SCRIPT_RANGES[script]]
    letters = [char for char in query if char.isalpha()]
    if not letters:
        return False
    return all(any(start <= ord(char) <= end for start, end in ranges) for char in letters)


def _has_forbidden_topic(query: str) -> bool:
    """Return whether the query mentions children, teenagers or nudity."""
    lowered = query.casefold()
    words = set(_WORD_RE.findall(lowered))
    if words & (_CHILD_WORDS | _NUDITY_WORDS):
        return True
    return any(stem in lowered for stem in (*_CHILD_STEMS, *_NUDITY_STEMS))
