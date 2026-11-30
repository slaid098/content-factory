"""Script rules of title validation."""

from __future__ import annotations

from content_factory.services.titles.text import validate_title


def test_validate_title_rejects_mixed_cyrillic_and_cjk() -> None:
    assert validate_title("Привет, как дела 你好世界", "ru") is False


def test_validate_title_rejects_cjk_for_russian() -> None:
    assert validate_title("你好世界你好世界", "ru") is False
    assert validate_title("你好世界 你好世界 你好世界 你好世界", "ru") is False


def test_validate_title_rejects_latin_word_in_russian_title() -> None:
    assert validate_title("Привет, купи Nike сегодня", "ru") is False


def test_validate_title_rejects_cyrillic_word_in_english_title() -> None:
    assert validate_title("Hello world, привет", "en") is False


def test_validate_title_accepts_cyrillic_yo() -> None:
    assert validate_title("Ёлка и снег, зима пришла", "ru") is True


def test_validate_title_allows_digits_and_punctuation() -> None:
    assert validate_title("Привет 123, как дела", "ru") is True


def test_validate_title_rejects_digits_and_punctuation_only() -> None:
    assert validate_title("12345 67890 12345", "en") is False


def test_validate_title_rejects_empty_and_short_titles() -> None:
    assert validate_title("", "ru") is False
    assert validate_title("Я", "ru") is False


def test_validate_title_rejects_too_long_title() -> None:
    assert validate_title("а" * 36 + " " + "б" * 35, "ru") is False


def test_validate_title_accepts_latin_for_unknown_language() -> None:
    assert validate_title("Morning light in the kitchen", "xx") is True
