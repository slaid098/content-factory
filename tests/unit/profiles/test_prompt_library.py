"""Unified prompt library: database text roles, checks, topics and rotation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml
from tests.unit.common.profile_text_helpers import (
    profile_db_id,
    prompt_versions,
    read_text_prompt,
    seed_check,
    seed_text_prompt,
    seed_text_prompts,
    seed_text_settings,
    seed_topic,
)
from tests.unit.generator.helpers import make_profile

from content_factory.constants import PROFILES_DIR
from content_factory.exceptions.generator import ProfileError
from content_factory.services.generator.profiles import load_profile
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


def test_profile_text_roles_load_from_database_without_changing_files(tmp_path: Path) -> None:
    directory = make_profile(
        tmp_path / PROFILES_DIR,
        "psychology/profile_9",
        extra={"jade": {"rubric": "jade_rubric.txt"}},
    )
    text_path = directory / "text_prompt.txt"
    rubric_path = directory / "jade_rubric.txt"
    text_path.write_text("Голос: спокойный и живой.\n", encoding="utf-8")
    rubric_path.write_text("МОЯ ФАЙЛОВАЯ РУБРИКА: оцени сцены.\n", encoding="utf-8")
    _write_library(
        directory,
        {
            "text": [{"id": "legacy_file", "body": "Текст из prompts.yaml."}],
        },
    )
    profile_id = profile_db_id(tmp_path, "psychology/profile_9")
    seed_text_prompt(
        tmp_path,
        profile_id,
        "Голос из базы: спокойный и живой.\n",
        title="Голос профиля",
        description="Основная карточка из БД",
    )
    seed_check(
        tmp_path,
        profile_id,
        check_id="jade",
        stage="text",
        name="Jade профиля",
        description="Проверка текста из БД",
        prompt="РУБРИКА ИЗ БД: оцени сцены.",
    )
    before = _snapshot(directory)

    result = read_profile_prompts(tmp_path, "psychology/profile_9")

    assert _snapshot(directory) == before
    assert text_path.read_text(encoding="utf-8") == "Голос: спокойный и живой.\n"
    assert result.roles["text"].count == 1
    text_card = result.roles["text"].cards[0]
    assert text_card.id == "main"
    assert text_card.body == "Голос из базы: спокойный и живой.\n"
    assert text_card.title == "Голос профиля"
    assert text_card.description == "Основная карточка из БД"
    assert result.roles["video"].count == 3
    assert [card.id for card in result.roles["video"].cards] == ["c01", "c02", "c03"]
    assert all("{" not in card.body for card in result.roles["video"].cards)
    assert result.roles["image"].count == 0
    assert result.roles["image"].next is None
    assert result.roles["image"].message
    assert result.roles["qa"].count == 1
    assert result.roles["qa"].cards[0].id == "jade"
    assert result.roles["qa"].cards[0].title == "Jade профиля"
    assert result.roles["qa"].cards[0].description == "Проверка текста из БД"
    assert result.roles["qa"].cards[0].body == "РУБРИКА ИЗ БД: оцени сцены."
    assert result.roles["qa"].rotation == "fixed"
    assert [item.id for item in result.modifiers] == ["negative_prompt"]
    assert result.modifiers[0].body == "blurry, low quality"
    assert result.template is not None
    assert result.template.filename == "prompt_template.txt"
    assert result.photo is not None
    assert result.photo.filename == "profile_prompts:main"
    assert result.photo.text == "Голос из базы: спокойный и живой.\n"


def test_explicit_library_qa_card_is_served_without_database_rows(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    (directory / "jade_rubric.txt").write_text("ФАЙЛОВАЯ РУБРИКА", encoding="utf-8")
    _write_library(
        directory,
        {"qa": {"id": "judge", "title": "Судья", "body": "РУБРИКА ИЗ БИБЛИОТЕКИ"}},
    )

    result = read_profile_prompts(tmp_path, "dating/profile_2")

    qa = result.roles["qa"]
    assert qa.count == 1
    assert [card.id for card in qa.cards] == ["judge"]
    assert qa.cards[0].title == "Судья"
    assert qa.cards[0].body == "РУБРИКА ИЗ БИБЛИОТЕКИ"
    assert qa.rotation == "fixed"
    assert qa.next == "judge"
    assert qa.message is None
    assert result.checks == ()
    assert result.topics == ()
    assert result.roles["text"].count == 0
    assert result.photo is None


def test_missing_jade_row_leaves_qa_role_empty_without_file_fallback(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    (directory / "jade_rubric.txt").write_text("ФАЙЛОВАЯ РУБРИКА", encoding="utf-8")

    result = read_profile_prompts(tmp_path, "dating/profile_2")

    qa = result.roles["qa"]
    assert qa.count == 0
    assert qa.cards == ()
    assert qa.rotation == "none"
    assert qa.next is None
    assert qa.message
    assert result.checks == ()
    assert result.topics == ()
    assert result.text_settings.writer_model is None
    assert result.text_settings.writer_reasoning_effort is None
    assert result.text_settings.topic_window == 50
    assert result.text_settings.title_window == 50
    assert result.roles["text"].count == 0
    assert result.roles["text"].next is None
    assert result.roles["text"].message
    assert result.photo is None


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


def test_database_supplies_multiple_text_cards_in_position_order(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    profile_id = profile_db_id(tmp_path, "dating/profile_2")
    seed_text_prompts(
        tmp_path,
        profile_id,
        [
            {
                "id": "evening",
                "title": "Вечерняя",
                "description": "Спокойный вечерний текст",
                "body": "Пиши вечерний вариант.",
                "position": 2,
            },
            {
                "id": "morning",
                "title": "Утренняя",
                "description": "Тёплый утренний текст",
                "body": "Пиши утренний вариант.",
                "position": 1,
            },
            {
                "id": "disabled",
                "title": "Выключенная",
                "body": "Не должна попасть в выдачу.",
                "position": 0,
                "enabled": False,
            },
        ],
    )
    _write_library(
        directory,
        {
            "text": [
                {
                    "id": "legacy",
                    "title": "Старая",
                    "body": "Текст из prompts.yaml.",
                }
            ]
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
    assert load_profile("dating/profile_2", tmp_path / PROFILES_DIR).name == "dating/profile_2"


def test_cursor_reflects_next_text_and_video_cards(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    profile_id = profile_db_id(tmp_path, "dating/profile_2")
    seed_text_prompts(
        tmp_path,
        profile_id,
        [
            {"id": "t1", "body": "Первый текст.", "position": 0},
            {"id": "t2", "body": "Второй текст.", "position": 1},
        ],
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
    assert _snapshot(directory)


def test_stale_text_cursor_is_normalized_after_card_removal(tmp_path: Path) -> None:
    make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    profile_id = profile_db_id(tmp_path, "dating/profile_2")
    seed_text_prompts(
        tmp_path,
        profile_id,
        [
            {"id": "t1", "body": "Первый текст.", "position": 0},
            {"id": "t3", "body": "Третий текст.", "position": 2},
        ],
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


def test_missing_or_broken_text_cursor_uses_first_card(tmp_path: Path) -> None:
    make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    profile_id = profile_db_id(tmp_path, "dating/profile_2")
    seed_text_prompts(
        tmp_path,
        profile_id,
        [
            {"id": "first", "body": "Первый.", "position": 0},
            {"id": "second", "body": "Второй.", "position": 1},
        ],
    )
    output = tmp_path / "generated"
    profile_out = output / "ru" / "dating_profile_2"
    profile_out.mkdir(parents=True)

    missing = read_profile_prompts(tmp_path, "dating/profile_2", output_dir=output)
    assert missing.roles["text"].next == "first"

    (profile_out / "text_rotation.json").write_text("{broken", encoding="utf-8")
    broken = read_profile_prompts(tmp_path, "dating/profile_2", output_dir=output)
    assert broken.roles["text"].next == "first"


def test_write_text_prompt_updates_main_card_without_touching_files(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    profile_id = profile_db_id(tmp_path, "dating/profile_2")
    seed_text_prompt(
        tmp_path,
        profile_id,
        "Старый текст.",
        title="Первый",
        description="Описание",
        position=2,
    )
    seed_text_prompts(
        tmp_path,
        profile_id,
        [{"id": "t2", "title": "Второй", "body": "Второй текст.", "position": 1}],
    )
    before = _snapshot(directory)

    written = write_text_prompt(tmp_path, "dating/profile_2", "Новый текст.")

    assert written.filename == "profile_prompts:main"
    assert written.text == "Новый текст."
    assert _snapshot(directory) == before
    stored = read_text_prompt(tmp_path, profile_id)
    assert stored is not None
    assert stored.body == "Новый текст."
    assert stored.title == "Первый"
    assert stored.description == "Описание"
    assert stored.position == 2
    assert stored.enabled is True
    versions = prompt_versions(tmp_path, profile_id)
    assert [version.version for version in versions] == [1, 2]
    assert [version.body for version in versions] == ["Старый текст.", "Новый текст."]

    repeated = write_text_prompt(tmp_path, "dating/profile_2", "Новый текст.")

    assert repeated == written
    assert [version.version for version in prompt_versions(tmp_path, profile_id)] == [1, 2]
    result = read_profile_prompts(tmp_path, "dating/profile_2")
    assert [card.id for card in result.roles["text"].cards] == ["t2", "main"]
    assert result.roles["text"].cards[1].title == "Первый"
    assert result.roles["text"].cards[1].description == "Описание"
    assert result.roles["text"].cards[1].body == "Новый текст."


def test_write_text_prompt_creates_main_at_position_zero(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    profile_id = profile_db_id(tmp_path, "dating/profile_2")
    before = _snapshot(directory)

    written = write_text_prompt(tmp_path, "dating/profile_2", "Текст новой карточки.")

    assert written.filename == "profile_prompts:main"
    assert _snapshot(directory) == before
    stored = read_text_prompt(tmp_path, profile_id)
    assert stored is not None
    assert stored.position == 0
    assert stored.enabled is True
    assert stored.body == "Текст новой карточки."
    assert [version.body for version in prompt_versions(tmp_path, profile_id)] == [
        "Текст новой карточки."
    ]


def test_card_photo_loads_without_unused_looks_template_and_image_prompts(
    tmp_path: Path,
) -> None:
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
    profile_id = profile_db_id(tmp_path, "dating/posts_1")
    seed_text_prompt(tmp_path, profile_id, "Текст поста из БД.", card_id="post_main")
    seed_check(tmp_path, profile_id, check_id="jade", prompt="Рубрика Jade из БД.")

    profile = load_profile("dating/posts_1", tmp_path / PROFILES_DIR)
    result = read_profile_prompts(tmp_path, "dating/posts_1")

    assert profile.profile_type.value == "posts"
    assert result.roles["image"].count == 0
    assert result.roles["image"].cards == ()
    assert result.roles["image"].message
    assert result.roles["text"].count == 1
    assert result.roles["text"].cards[0].body == "Текст поста из БД."
    assert result.roles["qa"].count == 1
    assert result.roles["video"].count == 0
    assert result.roles["video"].message
    assert result.photo is not None
    assert result.photo.filename == "profile_prompts:post_main"
    assert result.photo.text == "Текст поста из БД."


def test_posts_profile_with_database_text_cards_needs_no_legacy_text_prompt(
    tmp_path: Path,
) -> None:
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
                {"id": "legacy", "body": "Старый пост из prompts.yaml."},
            ]
        },
    )
    profile_id = profile_db_id(tmp_path, "dating/posts_2")
    seed_text_prompts(
        tmp_path,
        profile_id,
        [
            {"id": "post_1", "body": "Первый пост.", "position": 0},
            {"id": "post_2", "body": "Второй пост.", "position": 1},
        ],
    )

    profile = load_profile("dating/posts_2", tmp_path / PROFILES_DIR)
    result = read_profile_prompts(tmp_path, "dating/posts_2")

    assert profile.font is not None
    assert [card.id for card in result.roles["text"].cards] == ["post_1", "post_2"]
    assert result.photo is not None
    assert result.photo.filename == "profile_prompts:post_1"
    assert result.photo.text == "Первый пост."


def test_profile_without_db_rows_loads_and_explains_empty_roles(tmp_path: Path) -> None:
    directory = make_profile(
        tmp_path / PROFILES_DIR,
        "dating/profile_3",
        pipeline=["generation", "assembly"],
    )
    (directory / "text_prompt.txt").unlink()
    (directory / "jade_rubric.txt").write_text("ФАЙЛОВАЯ РУБРИКА", encoding="utf-8")

    profile = load_profile("dating/profile_3", tmp_path / PROFILES_DIR)
    result = read_profile_prompts(tmp_path, "dating/profile_3")

    assert profile.font is None
    assert result.photo is None
    assert result.roles["text"].count == 0
    assert result.roles["text"].message
    assert result.roles["video"].count == 3
    assert result.roles["image"].count == 0
    assert result.roles["image"].message
    assert result.roles["qa"].count == 0
    assert result.roles["qa"].rotation == "none"
    assert result.roles["qa"].next is None
    assert result.roles["qa"].message
    assert result.checks == ()
    assert result.topics == ()
    assert result.text_settings.topic_window == 50
    assert result.text_settings.title_window == 50


def test_topics_and_text_settings_are_read_from_database(tmp_path: Path) -> None:
    make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    profile_id = profile_db_id(tmp_path, "dating/profile_2")
    seed_topic(
        tmp_path,
        profile_id,
        "Первая тема",
        use_count=2,
        last_used_at="2026-01-01T10:00:00Z",
    )
    seed_topic(tmp_path, profile_id, "Выключенная тема", active=False)
    seed_topic(tmp_path, profile_id, "Третья тема")
    seed_text_settings(
        tmp_path,
        profile_id,
        writer_model="writer-x",
        writer_reasoning_effort="low",
        topic_window=30,
        title_window=40,
    )

    result = read_profile_prompts(tmp_path, "dating/profile_2")

    assert [topic.text for topic in result.topics] == [
        "Первая тема",
        "Выключенная тема",
        "Третья тема",
    ]
    first, second, third = result.topics
    assert first.active is True
    assert first.use_count == 2
    assert first.last_used_at == "2026-01-01T10:00:00Z"
    assert second.active is False
    assert second.use_count == 0
    assert second.last_used_at is None
    assert third.active is True
    assert result.text_settings.writer_model == "writer-x"
    assert result.text_settings.writer_reasoning_effort == "low"
    assert result.text_settings.topic_window == 30
    assert result.text_settings.title_window == 40


def test_malformed_image_library_surfaces_even_when_database_has_text(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    profile_id = profile_db_id(tmp_path, "dating/profile_2")
    seed_text_prompt(tmp_path, profile_id, "Текст из БД.")
    (directory / "prompts.yaml").write_text("roles: [\n", encoding="utf-8")
    (directory / "jade_rubric.txt").write_text("", encoding="utf-8")

    with pytest.raises(ProfileError, match="не удалось прочитать"):
        read_profile_prompts(tmp_path, "dating/profile_2")


def test_image_role_reads_image_prompt_fallback_from_file(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR, "dating/profile_2")
    (directory / "image_prompt.txt").write_text("Промпт изображения из файла.", encoding="utf-8")

    result = read_profile_prompts(tmp_path, "dating/profile_2")

    image = result.roles["image"]
    assert image.count == 1
    assert image.cards[0].body == "Промпт изображения из файла."
    assert image.next == "image_prompt"
