"""Unified prompt library: read-time migration, roles and card rotation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml
from tests.unit.generator.helpers import make_profile

from content_factory.constants import PROFILES_DIR
from content_factory.exceptions.generator import ProfileError
from content_factory.services.generator import jade
from content_factory.services.generator.profiles import load_profile, text_prompt
from content_factory.services.profiles.prompts import read_profile_prompts, write_text_prompt


def _snapshot(directory: Path) -> dict[str, str]:
    """Return sha256 of every file of a profile to detect disk writes."""
    return {
        path.relative_to(directory).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def _write_library(directory: Path, payload: dict[str, object]) -> None:
    """Write prompts.yaml atomically for one test profile."""
    (directory / "prompts.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


def test_legacy_profile_is_migrated_on_read_without_changing_files(tmp_path: Path) -> None:
    directory = make_profile(
        tmp_path / PROFILES_DIR,
        "psychology/profile_9",
        extra={"jade": {"rubric": "jade_rubric.txt"}},
    )
    text_path = directory / "text_prompt.txt"
    rubric_path = directory / "jade_rubric.txt"
    text_path.write_text("Голос: спокойный и живой.\n", encoding="utf-8")
    rubric_path.write_text("МОЯ РУБРИКА: оцени сцены.\n", encoding="utf-8")
    before = _snapshot(directory)

    result = read_profile_prompts(tmp_path, "psychology/profile_9")

    assert _snapshot(directory) == before
    assert text_path.read_text(encoding="utf-8") == "Голос: спокойный и живой.\n"
    assert result.roles["text"].count == 1
    text_card = result.roles["text"].cards[0]
    assert text_card.id == "text_prompt"
    assert text_card.body == "Голос: спокойный и живой.\n"
    assert text_card.title
    assert text_card.description
    assert result.roles["video"].count == 3
    assert [card.id for card in result.roles["video"].cards] == ["c01", "c02", "c03"]
    assert all("{" not in card.body for card in result.roles["video"].cards)
    assert result.roles["image"].count == 0
    assert result.roles["image"].next is None
    assert result.roles["image"].message
    assert result.roles["qa"].count == 1
    assert result.roles["qa"].cards[0].body == "МОЯ РУБРИКА: оцени сцены."
    assert result.roles["qa"].cards[0].id == "jade"
    assert result.roles["qa"].rotation == "fixed"
    assert [item.id for item in result.modifiers] == ["negative_prompt"]
    assert result.modifiers[0].body == "blurry, low quality"
    assert result.template is not None
    assert result.template.filename == "prompt_template.txt"
    assert result.photo is not None
    assert result.photo.text == "Голос: спокойный и живой.\n"


def test_builtin_jade_rubric_is_exposed_as_the_qa_card(tmp_path: Path) -> None:
    make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")

    result = read_profile_prompts(tmp_path, "dating/profile_2")

    qa = result.roles["qa"]
    assert qa.count == 1
    assert qa.next == "jade"
    assert qa.cards[0].body.startswith("Ты — Jade")
    assert qa.rotation == "fixed"


def test_legacy_video_prompt_file_builds_video_cards(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    (directory / "prompt_template.txt").unlink()
    (directory / "video_prompt.txt").write_text(
        "A {age}-year-old woman in {day|evening} light.",
        encoding="utf-8",
    )

    result = read_profile_prompts(tmp_path, "dating/profile_2")

    assert result.template is not None
    assert result.template.filename == "video_prompt.txt"
    video = result.roles["video"]
    assert video.count == 3
    assert [card.id for card in video.cards] == ["c01", "c02", "c03"]
    assert all("{" not in card.body for card in video.cards)
    assert all("light." in card.body for card in video.cards)


def test_explicit_qa_card_overrides_the_jade_and_file_rubric(tmp_path: Path) -> None:
    directory = make_profile(
        tmp_path / PROFILES_DIR,
        "dating/profile_2",
        extra={"jade": {"rubric": "jade_rubric.txt"}},
    )
    (directory / "jade_rubric.txt").write_text("ФАЙЛОВАЯ РУБРИКА", encoding="utf-8")
    _write_library(
        directory,
        {"qa": {"id": "judge", "title": "Судья", "body": "РУБРИКА ИЗ БИБЛИОТЕКИ"}},
    )

    profile = load_profile("dating/profile_2", tmp_path / PROFILES_DIR)
    result = read_profile_prompts(tmp_path, "dating/profile_2")

    assert result.roles["qa"].count == 1
    assert result.roles["qa"].cards[0].id == "judge"
    assert result.roles["qa"].cards[0].body == "РУБРИКА ИЗ БИБЛИОТЕКИ"
    assert jade.rubric_text(profile) == "РУБРИКА ИЗ БИБЛИОТЕКИ"


def test_prompts_yaml_supplies_multiple_text_cards_and_stable_metadata(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    _write_library(
        directory,
        {
            "roles": {
                "text": {
                    "cards": [
                        {
                            "id": "morning",
                            "title": "Утренняя",
                            "description": "Тёплый утренний текст",
                            "body": "Пиши утренний вариант.",
                        },
                        {
                            "id": "evening",
                            "title": "Вечерняя",
                            "description": "Спокойный вечерний текст",
                            "body": "Пиши вечерний вариант.",
                        },
                    ]
                }
            }
        },
    )

    result = read_profile_prompts(tmp_path, "dating/profile_2")

    role = result.roles["text"]
    assert role.count == 2
    assert role.rotation == "round_robin"
    assert role.next == "morning"
    assert [card.id for card in role.cards] == ["morning", "evening"]
    assert role.cards[0].title == "Утренняя"
    assert role.cards[0].description == "Тёплый утренний текст"
    assert role.cards[0].body == "Пиши утренний вариант."
    assert text_prompt(load_profile("dating/profile_2", tmp_path / PROFILES_DIR)) == (
        "Пиши утренний вариант."
    )


def test_cursor_reflects_next_text_and_video_cards(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    _write_library(
        directory,
        {
            "text": [
                {"id": "t1", "body": "Первый текст."},
                {"id": "t2", "body": "Второй текст."},
            ]
        },
    )
    output = tmp_path / "generated"
    profile_out = output / "ru" / "dating_profile_2"
    profile_out.mkdir(parents=True)
    (profile_out / "rotation.json").write_text(
        json.dumps({"last_look_id": "c01", "run_id": "run", "updated_at": "now"}),
        encoding="utf-8",
    )
    (profile_out / "text_rotation.json").write_text(
        json.dumps({"next_card_id": "t2", "last_card_id": "t1", "run_id": "run"}),
        encoding="utf-8",
    )

    result = read_profile_prompts(
        tmp_path,
        "dating/profile_2",
        output_dir=output,
    )

    assert result.roles["text"].next == "t2"
    assert result.roles["video"].next == "c02"


def test_stale_text_cursor_is_normalized_after_card_removal(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    _write_library(
        directory,
        {
            "text": [
                {"id": "t1", "body": "Первый текст."},
                {"id": "t3", "body": "Третий текст."},
            ]
        },
    )
    output = tmp_path / "generated"
    profile_out = output / "ru" / "dating_profile_2"
    profile_out.mkdir(parents=True)
    (profile_out / "text_rotation.json").write_text(
        json.dumps({"next_card_id": "deleted", "last_card_id": "t1", "run_id": "run"}),
        encoding="utf-8",
    )

    result = read_profile_prompts(tmp_path, "dating/profile_2", output_dir=output)

    assert result.roles["text"].next == "t3"


def test_legacy_put_text_updates_the_first_library_card(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    _write_library(
        directory,
        {
            "text": [
                {"id": "t1", "title": "Первый", "body": "Старый текст."},
                {"id": "t2", "body": "Второй текст."},
            ]
        },
    )

    written = write_text_prompt(tmp_path, "dating/profile_2", "Новый текст.")

    assert written.filename == "prompts.yaml"
    result = read_profile_prompts(tmp_path, "dating/profile_2")
    assert [card.body for card in result.roles["text"].cards] == [
        "Новый текст.",
        "Второй текст.",
    ]


def test_card_photo_loads_without_unused_looks_template_and_image_prompts(tmp_path: Path) -> None:
    directory = make_profile(
        tmp_path / PROFILES_DIR,
        "dating/posts_1",
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo", "qa": ["image"]}],
        width=1080,
        height=1350,
        audio=False,
    )
    (directory / "looks.yaml").unlink()
    (directory / "prompt_template.txt").unlink()

    profile = load_profile("dating/posts_1", tmp_path / PROFILES_DIR)
    result = read_profile_prompts(tmp_path, "dating/posts_1")

    assert profile.profile_type.value == "posts"
    assert result.roles["image"].count == 0
    assert result.roles["image"].cards == ()
    assert result.roles["image"].message
    assert result.roles["text"].count == 1
    assert result.roles["qa"].count == 1
    assert result.roles["video"].count == 0
    assert result.roles["video"].message
    assert result.photo is not None
    assert result.photo.filename == "text_prompt.txt"


def test_posts_profile_with_library_text_cards_needs_no_legacy_text_prompt(tmp_path: Path) -> None:
    directory = make_profile(
        tmp_path / PROFILES_DIR,
        "dating/posts_2",
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo", "qa": ["image"]}],
        width=1080,
        height=1350,
        audio=False,
    )
    (directory / "text_prompt.txt").unlink()
    (directory / "looks.yaml").unlink()
    (directory / "prompt_template.txt").unlink()
    _write_library(
        directory,
        {
            "text": [
                {"id": "post_1", "body": "Первый пост."},
                {"id": "post_2", "body": "Второй пост."},
            ]
        },
    )

    profile = load_profile("dating/posts_2", tmp_path / PROFILES_DIR)
    result = read_profile_prompts(tmp_path, "dating/posts_2")

    assert profile.font is not None
    assert [card.id for card in result.roles["text"].cards] == ["post_1", "post_2"]
    assert result.photo is not None
    assert result.photo.filename == "prompts.yaml"


def test_profile_without_unused_prompts_loads_and_explains_empty_roles(tmp_path: Path) -> None:
    directory = make_profile(
        tmp_path / PROFILES_DIR,
        "dating/profile_3",
        pipeline=["generation", "assembly"],
    )
    (directory / "text_prompt.txt").unlink()

    profile = load_profile("dating/profile_3", tmp_path / PROFILES_DIR)
    result = read_profile_prompts(tmp_path, "dating/profile_3")

    assert profile.font is None
    assert result.photo is None
    assert result.roles["text"].count == 0
    assert result.roles["text"].message
    assert result.roles["video"].count == 3
    assert result.roles["image"].count == 0
    assert result.roles["image"].message
    assert result.roles["qa"].count == 1


def test_malformed_prompts_yaml_is_reported(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    (directory / "prompts.yaml").write_text("roles: [\n", encoding="utf-8")

    with pytest.raises(ProfileError, match="prompts.yaml"):
        read_profile_prompts(tmp_path, "dating/profile_2")
