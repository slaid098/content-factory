"""Prompt library helpers: document shapes, fallbacks, cards and writes."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from content_factory.exceptions.generator import ProfileError
from content_factory.utils import prompt_library
from content_factory.utils.prompt_library import (
    qa_card,
    qa_card_count,
    read_image_cards,
    read_library_role,
    read_modifiers,
    read_negative_prompt,
    read_text_cards,
    rubric_text,
    video_cards_from_looks,
    write_text_card,
)


def _write(directory: Path, payload: object, name: str = "prompts.yaml") -> Path:
    """Write a YAML document into the profile directory."""
    path = directory / name
    path.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


def _look(
    look_id: str,
    values: dict[str, object] | None = None,
    *,
    prompt: str | None = None,
) -> SimpleNamespace:
    """Build the look fields the video-card view reads."""
    return SimpleNamespace(id=look_id, values={} if values is None else values, prompt=prompt)


def test_read_library_role_handles_absent_empty_and_broken_documents(tmp_path: Path) -> None:
    assert read_library_role(tmp_path, "text") == ()

    (tmp_path / "prompts.yaml").write_text("", encoding="utf-8")
    assert read_library_role(tmp_path, "text") == ()

    _write(tmp_path, ["not", "a", "mapping"])
    with pytest.raises(ProfileError, match="должен быть словарём"):
        read_library_role(tmp_path, "text")

    (tmp_path / "prompts.yaml").write_bytes(b"\xff\xfe")
    with pytest.raises(ProfileError, match="не удалось прочитать"):
        read_library_role(tmp_path, "text")


def test_read_library_role_accepts_supported_document_shapes(tmp_path: Path) -> None:
    shapes: list[tuple[dict[str, Any], list[str]]] = [
        ({"text": [{"id": "a", "body": "one"}]}, ["a"]),
        ({"roles": {"text": {"cards": [{"id": "b", "body": "two"}]}}}, ["b"]),
        ({"prompts": {"text": {"items": [{"id": "c", "body": "three"}]}}}, ["c"]),
        ({"cards": {"text": [{"id": "d", "body": "four"}]}}, ["d"]),
        ({"text": "five"}, ["text"]),
        ({"text": {"id": "e", "prompt": "six"}}, ["e"]),
        ({"text": {"one": {"body": "7"}, "two": {"text": "8"}}}, ["one", "two"]),
        ({"text": {"body": "nine", "title": "Заголовок"}}, ["text_01"]),
    ]
    for payload, ids in shapes:
        _write(tmp_path, payload)
        cards = read_library_role(tmp_path, "text")
        assert [card.id for card in cards] == ids
        assert all(card.body for card in cards)


def test_read_library_role_rejects_broken_cards(tmp_path: Path) -> None:
    cases: list[tuple[dict[str, Any], str]] = [
        ({"text": [42]}, "должна быть словарём"),
        ({"text": [{"id": "a", "body": "  "}]}, "пустое тело"),
        ({"text": [{"id": "a", "body": "x"}, {"id": "a", "body": "y"}]}, "повтор id"),
        ({"text": 42}, "должна быть списком"),
    ]
    for payload, message in cases:
        _write(tmp_path, payload)
        with pytest.raises(ProfileError, match=message):
            read_library_role(tmp_path, "text")


def test_read_library_role_builds_defaults_and_truncates(tmp_path: Path) -> None:
    long_body = "Строка " * 60
    _write(
        tmp_path,
        {
            "text": [
                {"body": long_body},
                {"id": "second", "body": "x", "description": "d" * 250},
            ]
        },
    )

    first, second = read_library_role(tmp_path, "text")

    assert first.id == "text_01"
    assert first.title == "Карточка text_01"
    assert first.description.startswith("Строка Строка")
    assert first.description.endswith("…")
    assert len(first.description) == 119
    assert second.title == "Карточка second"
    assert second.description == "d" * 199 + "…"


def test_read_text_cards_falls_back_to_legacy_file(tmp_path: Path) -> None:
    (tmp_path / "text_prompt.txt").write_text("\nГолос профиля.\n", encoding="utf-8")

    cards = read_text_cards(tmp_path)

    assert [card.id for card in cards] == ["text_prompt"]
    assert cards[0].title == "Основной текстовый промпт"
    assert cards[0].description == "Голос профиля."
    assert cards[0].body.strip() == "Голос профиля."


def test_read_text_cards_prefers_explicit_library(tmp_path: Path) -> None:
    _write(tmp_path, {"text": [{"id": "main", "body": "Из библиотеки"}]})
    (tmp_path / "text_prompt.txt").write_text("Файл", encoding="utf-8")

    cards = read_text_cards(tmp_path)

    assert [card.id for card in cards] == ["main"]
    assert cards[0].body == "Из библиотеки"


def test_read_image_cards_reads_library_then_file(tmp_path: Path) -> None:
    assert read_image_cards(tmp_path) == ()

    (tmp_path / "image_prompt.txt").write_text("  \n", encoding="utf-8")
    assert read_image_cards(tmp_path) == ()

    (tmp_path / "image_prompt.txt").write_text("Портрет", encoding="utf-8")
    assert [(card.id, card.body) for card in read_image_cards(tmp_path)] == [
        ("image_prompt", "Портрет")
    ]

    _write(tmp_path, {"image": [{"id": "main", "body": "Из библиотеки"}]})
    assert [(card.id, card.body) for card in read_image_cards(tmp_path)] == [
        ("main", "Из библиотеки")
    ]


def test_read_image_cards_surfaces_read_errors(tmp_path: Path) -> None:
    (tmp_path / "image_prompt.txt").write_bytes(b"\xff\xfe")

    with pytest.raises(ProfileError, match="не удалось прочитать"):
        read_image_cards(tmp_path)


def test_read_negative_prompt_and_modifiers(tmp_path: Path) -> None:
    assert read_negative_prompt(tmp_path) is None
    assert read_modifiers(tmp_path) == ()

    (tmp_path / "negative_prompt.txt").write_text("  \n", encoding="utf-8")
    assert read_negative_prompt(tmp_path) is None
    assert read_modifiers(tmp_path) == ()

    (tmp_path / "negative_prompt.txt").write_text("blurry, low quality", encoding="utf-8")
    assert read_negative_prompt(tmp_path) == "blurry, low quality"
    modifiers = read_modifiers(tmp_path)
    assert [item.id for item in modifiers] == ["negative_prompt"]
    assert modifiers[0].body == "blurry, low quality"


def test_read_negative_prompt_surfaces_read_errors(tmp_path: Path) -> None:
    (tmp_path / "negative_prompt.txt").write_bytes(b"\xff\xfe")

    with pytest.raises(ProfileError, match="не удалось прочитать"):
        read_negative_prompt(tmp_path)


def test_rubric_text_prefers_qa_card_then_profile_rubric(tmp_path: Path) -> None:
    directory = tmp_path / "profile"
    directory.mkdir()
    _write(directory, {"qa": {"id": "jade", "body": "  РУБРИКА ИЗ БИБЛИОТЕКИ  "}})

    profile = SimpleNamespace(dir=directory, jade=SimpleNamespace(rubric="ФАЙЛОВАЯ"))
    assert rubric_text(profile) == "РУБРИКА ИЗ БИБЛИОТЕКИ"

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    profile = SimpleNamespace(dir=empty_dir, jade=SimpleNamespace(rubric="ФАЙЛОВАЯ"))
    assert rubric_text(profile) == "ФАЙЛОВАЯ"

    profile = SimpleNamespace(dir=empty_dir, jade=SimpleNamespace(rubric=""))
    assert rubric_text(profile) == prompt_library.DEFAULT_RUBRIC

    assert rubric_text(SimpleNamespace(), default="СВОЯ") == "СВОЯ"


def test_video_cards_from_looks_use_override_template_or_description() -> None:
    looks = (
        _look("c01", {"title": "Первый", "description": "Описание"}, prompt="Свой промпт"),
        _look("c02", {"scene": "кухня"}, prompt=None),
        _look("c03", {}, prompt=None),
    )

    cards = video_cards_from_looks(looks, None)

    assert cards[0].title == "Первый"
    assert cards[0].description == "Описание"
    assert cards[0].body == "Свой промпт"
    assert cards[0].overridden is True
    assert cards[1].title == "Карточка c02"
    assert cards[1].description == "scene: кухня"
    assert cards[1].body == "scene: кухня"
    assert cards[2].description == "Видео-карточка c03"
    assert cards[2].body == "Видео-карточка c03"

    templated = video_cards_from_looks((_look("c02", {"scene": "кухня"}),), "Сцена: {scene}")
    assert templated[0].body == "Сцена: кухня"
    assert templated[0].overridden is False


def test_qa_card_titles_depend_on_custom_flag() -> None:
    builtin = qa_card("текст", custom=False)
    custom = qa_card("текст", custom=True)

    assert builtin.id == custom.id == "jade"
    assert builtin.title == custom.title == "Jade"
    assert "Встроенная" in builtin.description
    assert "Пользовательская" in custom.description


def test_qa_card_count_totals_base_and_custom_enabled_checks(tmp_path: Path) -> None:
    assert qa_card_count(tmp_path, ()) == 1
    assert qa_card_count(tmp_path, [{"kind": "jade", "id": "jade"}]) == 1
    assert (
        qa_card_count(
            tmp_path,
            [
                {"kind": "clef", "id": "clef_frame"},
                {"kind": "llm", "id": "judge"},
                {"kind": "clef", "id": "off", "enabled": False},
                {"kind": "jade", "id": "jade"},
                {"kind": "check", "id": "plain"},
                SimpleNamespace(kind="clef", id="object", enabled=True),
                SimpleNamespace(kind="llm", id="disabled", enabled=False),
            ],
        )
        == 4
    )

    _write(tmp_path, {"qa": [{"id": "one", "body": "a"}, {"id": "two", "body": "b"}]})
    assert qa_card_count(tmp_path, []) == 2


def test_write_text_card_updates_legacy_file(tmp_path: Path) -> None:
    assert write_text_card(tmp_path, "Новый текст") == "text_prompt.txt"
    assert (tmp_path / "text_prompt.txt").read_text(encoding="utf-8") == "Новый текст"


def test_write_text_card_updates_first_library_card(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {"text": [{"id": "main", "prompt": "старый"}, {"id": "second", "body": "второй"}]},
    )

    assert write_text_card(tmp_path, "новый") == "prompts.yaml"

    payload = yaml.safe_load((tmp_path / "prompts.yaml").read_text(encoding="utf-8"))
    assert payload["text"][0]["prompt"] == "новый"
    assert payload["text"][1]["body"] == "второй"


def test_write_text_card_reports_broken_library(tmp_path: Path) -> None:
    _write(tmp_path, ["not", "a", "mapping"])
    with pytest.raises(ProfileError, match="должен быть словарём"):
        write_text_card(tmp_path, "x")

    (tmp_path / "prompts.yaml").write_text("text: [", encoding="utf-8")
    with pytest.raises(ProfileError, match="не удалось прочитать"):
        write_text_card(tmp_path, "x")
