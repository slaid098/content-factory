from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from content_factory.config.settings import QueryGeneratorSettings, load_query_settings
from content_factory.exceptions import ConfigError
from content_factory.exceptions.errors import SupplierError
from content_factory.services.supplier.queries import (
    load_language_queries,
    read_language_queries,
)


def test_load_language_queries_reads_one_language(tmp_path: Path) -> None:
    (tmp_path / "ru.txt").write_text(
        "# comment\nкак пережить расставание\n\nкак пережить расставание\n",
        encoding="utf-8",
    )
    (tmp_path / "en.txt").write_text("how to get over a breakup\n", encoding="utf-8")

    queries = load_language_queries(tmp_path, "ru")

    assert [(item.query, item.language) for item in queries] == [
        ("как пережить расставание", "ru"),
    ]
    assert queries[0].source == tmp_path / "ru.txt"


def test_read_language_queries_keeps_order_and_duplicates(tmp_path: Path) -> None:
    (tmp_path / "ru.txt").write_text(
        "# comment\n  третий   запрос \nпервый\nтретий запрос\n",
        encoding="utf-8",
    )

    assert read_language_queries(tmp_path, "ru") == [
        "третий запрос",
        "первый",
        "третий запрос",
    ]


def test_read_language_queries_missing_file_returns_empty(tmp_path: Path) -> None:
    assert read_language_queries(tmp_path, "de") == []


def test_load_language_queries_normalizes_whitespace(tmp_path: Path) -> None:
    (tmp_path / "ru.txt").write_text("  как   пережить  \n", encoding="utf-8")

    assert load_language_queries(tmp_path, "ru")[0].query == "как пережить"


def test_load_language_queries_skips_comments_and_blank_lines(tmp_path: Path) -> None:
    (tmp_path / "ru.txt").write_text(
        "# only comment\n\n   \nзапрос\n  # indented comment\n",
        encoding="utf-8",
    )

    assert [item.query for item in load_language_queries(tmp_path, "ru")] == ["запрос"]


def test_load_language_queries_missing_file_returns_empty(tmp_path: Path) -> None:
    assert load_language_queries(tmp_path, "de") == []


def test_load_language_queries_empty_file_returns_empty(tmp_path: Path) -> None:
    (tmp_path / "ru.txt").write_text("# nothing\n", encoding="utf-8")

    assert load_language_queries(tmp_path, "ru") == []


def test_load_language_queries_handles_bom(tmp_path: Path) -> None:
    (tmp_path / "ru.txt").write_bytes("\ufeffзапрос\n".encode())

    assert [item.query for item in load_language_queries(tmp_path, "ru")] == ["запрос"]


def test_load_language_queries_shuffles_and_caps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "ru.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    monkeypatch.setattr(
        "content_factory.services.supplier.queries.random.shuffle",
        lambda items: items.reverse(),
    )

    queries = load_language_queries(tmp_path, "ru", max_queries=2)

    assert [item.query for item in queries] == ["three", "two"]


def test_load_language_queries_rejects_invalid_language(tmp_path: Path) -> None:
    with pytest.raises(SupplierError, match="недопустимый код языка"):
        load_language_queries(tmp_path, "../x")


@pytest.mark.parametrize("language", ["r", "RU", "ru-RU", "russian"])
def test_load_language_queries_rejects_codes_outside_the_format(
    tmp_path: Path,
    language: str,
) -> None:
    with pytest.raises(SupplierError, match="недопустимый код языка"):
        load_language_queries(tmp_path, language)


def test_load_language_queries_accepts_three_letter_code(tmp_path: Path) -> None:
    (tmp_path / "eng.txt").write_text("hello\n", encoding="utf-8")

    queries = load_language_queries(tmp_path, "eng")

    assert [(item.query, item.language) for item in queries] == [("hello", "eng")]


def test_load_language_queries_unreadable_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "ru.txt").write_text("запрос\n", encoding="utf-8")

    def fail(self: Path, *args: object, **kwargs: object) -> str:
        raise OSError("denied")

    monkeypatch.setattr(Path, "read_text", fail)

    with pytest.raises(SupplierError, match="не удалось прочитать"):
        load_language_queries(tmp_path, "ru")


def _clear_query_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop query generator variables so defaults are observable."""
    for name in (
        "QUERIES_MODEL",
        "QUERIES_TIMEOUT",
        "QUERIES_COOLDOWN_DAYS",
        "QUERIES_RETIRE_AFTER",
    ):
        monkeypatch.delenv(name, raising=False)


def test_query_generator_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_query_env(monkeypatch)

    settings = QueryGeneratorSettings()

    assert settings.model == "deepseek-v4.1-flash"
    assert settings.timeout_seconds == 60
    assert settings.cooldown_days == 7
    assert settings.retire_after == 3


def test_query_generator_settings_read_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_query_env(monkeypatch)
    monkeypatch.setenv("QUERIES_MODEL", "queries-model")
    monkeypatch.setenv("QUERIES_TIMEOUT", "30")
    monkeypatch.setenv("QUERIES_COOLDOWN_DAYS", "10")
    monkeypatch.setenv("QUERIES_RETIRE_AFTER", "5")

    settings = QueryGeneratorSettings()

    assert settings.model == "queries-model"
    assert settings.timeout_seconds == 30
    assert settings.cooldown_days == 10
    assert settings.retire_after == 5


def test_query_generator_settings_reject_two_retire_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_query_env(monkeypatch)
    monkeypatch.setenv("QUERIES_RETIRE_AFTER", "2")

    with pytest.raises(ValidationError):
        QueryGeneratorSettings()
    with pytest.raises(ConfigError, match="QUERIES_RETIRE_AFTER"):
        load_query_settings()
