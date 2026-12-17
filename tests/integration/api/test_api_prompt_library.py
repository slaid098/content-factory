"""Prompt library API: database role cards, checks, topics, settings and writes."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from tests.unit.common.profile_text_helpers import (
    profile_db_id,
    prompt_versions,
    read_text_prompt,
    seed_check,
    seed_text_prompt,
    seed_text_prompts,
    seed_text_settings,
    seed_topic,
    set_prompt_enabled,
    set_raw_reasoning_effort,
)
from tests.unit.generator.helpers import make_profile

from content_factory.api.app import create_app
from content_factory.constants import PROFILES_DIR

_TOKEN = "delivery-secret"
_PREFIX = "/api/v1/content/profiles"


@pytest.fixture
def data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the app at a temporary data directory and configure a token."""
    for name in (
        "CONTENT_FACTORY_DATA_DIR",
        "CONTENT_FACTORY_DELIVERY_TOKEN",
        "GENERATOR_OUTPUT_DIR",
        "GENERATOR_UNIQ_OUTPUT_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_TOKEN", _TOKEN)
    monkeypatch.setenv("GENERATOR_OUTPUT_DIR", str(tmp_path / "generated"))
    monkeypatch.setenv("GENERATOR_UNIQ_OUTPUT_DIR", str(tmp_path / "uniq"))
    return tmp_path


def _client() -> TestClient:
    return TestClient(create_app())


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {_TOKEN}"}


def _get(client: TestClient, path: str) -> httpx.Response:
    return client.get(path, headers=_headers())


def _snapshot(directory: Path) -> dict[str, str]:
    return {
        path.relative_to(directory).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def _video_profile(
    data_dir: Path,
    name: str = "profile_1",
    *,
    checks: list[dict[str, Any]] | None = None,
) -> Path:
    directory = make_profile(
        data_dir / PROFILES_DIR,
        f"dating/{name}",
        checks=checks,
        extra={"jade": {"rubric": "jade_rubric.txt"}},
    )
    (directory / "jade_rubric.txt").write_text(
        "МОЯ ФАЙЛОВАЯ РУБРИКА: оцени сцены.\n",
        encoding="utf-8",
    )
    (directory / "text_prompt.txt").write_text("Файловый текст карточки.\n", encoding="utf-8")
    return directory


def _posts_profile(data_dir: Path, name: str = "posts_1") -> Path:
    return make_profile(
        data_dir / PROFILES_DIR,
        f"dating/{name}",
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo", "qa": ["image"]}],
        width=1080,
        height=1350,
        audio=False,
    )


def _canonical_id(client: TestClient, legacy_id: str) -> str:
    response = _get(client, f"{_PREFIX}/{legacy_id}")
    assert response.status_code == 200
    return str(response.json()["id"])


def test_video_prompts_return_all_roles_and_keep_legacy_fields(data_dir: Path) -> None:
    directory = _video_profile(data_dir)
    profile_id = profile_db_id(data_dir, "dating/profile_1")
    seed_text_prompt(
        data_dir,
        profile_id,
        "Текст из БД.\n",
        title="Карточка из БД",
        description="Описание из БД",
    )
    seed_check(
        data_dir,
        profile_id,
        check_id="jade",
        stage="text",
        name="Jade DB",
        description="Проверка из БД",
        model="judge-db",
        reasoning_effort="high",
        prompt="РУБРИКА ИЗ БД.",
        criteria=("clarity",),
        floors={"clarity": 6},
        pass_score=85,
    )
    seed_topic(
        data_dir,
        profile_id,
        "Тема 1",
        use_count=2,
        last_used_at="2026-01-01T10:00:00Z",
    )
    seed_topic(data_dir, profile_id, "Тема 2", active=False)
    seed_text_settings(
        data_dir,
        profile_id,
        writer_model="writer-x",
        writer_reasoning_effort="low",
        topic_window=30,
        title_window=40,
    )
    before = _snapshot(directory)
    client = _client()
    legacy_path = f"{_PREFIX}/dating/profile_1/prompts"
    canonical_path = f"{_PREFIX}/{_canonical_id(client, 'dating/profile_1')}/prompts"

    response = _get(client, legacy_path)
    canonical = _get(client, canonical_path)

    assert response.status_code == 200
    assert canonical.status_code == 200
    assert response.json() == canonical.json()
    assert _snapshot(directory) == before
    body = response.json()
    assert body["template"]["filename"] == "prompt_template.txt"
    assert [card["id"] for card in body["cards"]] == ["c01", "c02", "c03"]
    assert body["photo"] == {
        "filename": "profile_prompts:main",
        "text": "Текст из БД.\n",
    }
    roles = body["roles"]
    assert list(roles) == ["text", "video", "image", "qa"]
    text = roles["text"]
    assert text["count"] == 1
    assert text["rotation"] == "round_robin"
    assert text["next"] == "main"
    assert text["cards"][0]["id"] == "main"
    assert text["cards"][0]["body"] == "Текст из БД.\n"
    assert text["cards"][0]["title"] == "Карточка из БД"
    assert text["cards"][0]["description"] == "Описание из БД"
    video = roles["video"]
    assert video["count"] == 3
    assert video["rotation"] == "round_robin"
    assert video["next"] == "c01"
    assert [card["id"] for card in video["cards"]] == ["c01", "c02", "c03"]
    assert all("{" not in card["body"] for card in video["cards"])
    image = roles["image"]
    assert image["count"] == 0
    assert image["rotation"] == "none"
    assert image["next"] is None
    assert image["cards"] == []
    assert image["message"]
    qa = roles["qa"]
    assert qa["count"] == 1
    assert qa["rotation"] == "fixed"
    assert qa["next"] == "jade"
    assert qa["cards"][0]["id"] == "jade"
    assert qa["cards"][0]["title"] == "Jade DB"
    assert qa["cards"][0]["description"] == "Проверка из БД"
    assert qa["cards"][0]["body"] == "РУБРИКА ИЗ БД."
    assert body["modifiers"] == [
        {
            "id": "negative_prompt",
            "title": "Негативный промпт",
            "description": "Исключающие слова для генерации изображения или видео",
            "body": "blurry, low quality",
        }
    ]
    assert body["checks"] == [
        {
            "id": "jade",
            "kind": "llm",
            "stage": "text",
            "enabled": True,
            "name": "Jade DB",
            "description": "Проверка из БД",
            "model": "judge-db",
            "reasoning_effort": "high",
            "prompt": "РУБРИКА ИЗ БД.",
            "questions": {},
            "rubric": None,
            "criteria": ["clarity"],
            "criteria_link": "profile.yaml#checks.jade.criteria",
            "criteria_prompts": {},
            "floors": {"clarity": 6},
            "pass_score": 85,
            "thresholds": {},
            "params": {},
            "artifact": None,
            "frames": None,
            "attempts": None,
            "timeout_seconds": None,
            "prompt_links": [
                "profile.yaml#checks.jade.prompt",
                "profile.yaml#checks.jade.criteria",
            ],
        }
    ]
    assert body["topics"] == [
        {
            "id": 1,
            "text": "Тема 1",
            "active": True,
            "use_count": 2,
            "last_used_at": "2026-01-01T10:00:00Z",
        },
        {
            "id": 2,
            "text": "Тема 2",
            "active": False,
            "use_count": 0,
            "last_used_at": None,
        },
    ]
    assert body["text_settings"] == {
        "writer_model": "writer-x",
        "writer_reasoning_effort": "low",
        "topic_window": 30,
        "title_window": 40,
    }
    assert str(data_dir) not in response.text
    assert _TOKEN not in response.text


def test_posts_prompts_load_without_unused_video_assets_and_expose_text_qa(
    data_dir: Path,
) -> None:
    directory = _posts_profile(data_dir)
    (directory / "looks.yaml").unlink()
    (directory / "prompt_template.txt").unlink()
    profile_id = profile_db_id(data_dir, "dating/posts_1")
    seed_text_prompt(data_dir, profile_id, "Текст поста из БД.")
    seed_check(data_dir, profile_id, check_id="jade", prompt="Рубрика поста из БД.")
    before = _snapshot(directory)
    client = _client()
    legacy_path = f"{_PREFIX}/dating/posts_1/prompts"
    canonical_path = f"{_PREFIX}/{_canonical_id(client, 'dating/posts_1')}/prompts"

    response = _get(client, legacy_path)

    assert response.status_code == 200
    assert _get(client, canonical_path).json() == response.json()
    assert _snapshot(directory) == before
    body = response.json()
    assert body["template"] is None
    assert body["cards"] == []
    assert body["photo"] == {
        "filename": "profile_prompts:main",
        "text": "Текст поста из БД.",
    }
    roles = body["roles"]
    assert roles["text"]["count"] == 1
    assert roles["text"]["cards"][0]["body"] == "Текст поста из БД."
    assert roles["qa"]["count"] == 1
    assert roles["qa"]["cards"][0]["body"] == "Рубрика поста из БД."
    assert roles["image"]["count"] == 0
    assert roles["image"]["message"]
    assert roles["video"]["count"] == 0
    assert roles["video"]["message"]


def test_prompts_reflect_text_and_video_rotation_cursors_without_writing(
    data_dir: Path,
) -> None:
    _video_profile(data_dir)
    profile_id = profile_db_id(data_dir, "dating/profile_1")
    seed_text_prompts(
        data_dir,
        profile_id,
        [
            {
                "id": "t1",
                "title": "Первый",
                "description": "Первый текст",
                "body": "Первый вариант.",
                "position": 0,
            },
            {
                "id": "t2",
                "title": "Второй",
                "description": "Второй текст",
                "body": "Второй вариант.",
                "position": 1,
            },
        ],
    )
    profile_out = data_dir / "generated" / "ru" / "dating_profile_1"
    profile_out.mkdir(parents=True)
    (profile_out / "rotation.json").write_text(
        json.dumps({"last_look_id": "c01", "run_id": "video-run", "updated_at": "now"}),
        encoding="utf-8",
    )
    text_cursor = profile_out / "text_rotation.json"
    text_cursor.write_text(
        json.dumps({"next_card_id": "t2", "last_card_id": "t1", "run_id": "text-run"}),
        encoding="utf-8",
    )
    cursor_before = text_cursor.read_bytes()
    client = _client()

    first = _get(client, f"{_PREFIX}/dating/profile_1/prompts").json()
    canonical = _get(
        client,
        f"{_PREFIX}/{_canonical_id(client, 'dating/profile_1')}/prompts",
    ).json()

    assert first == canonical
    assert first["roles"]["text"]["count"] == 2
    assert first["roles"]["text"]["next"] == "t2"
    assert [card["id"] for card in first["roles"]["text"]["cards"]] == ["t1", "t2"]
    assert first["roles"]["video"]["next"] == "c02"
    assert text_cursor.read_bytes() == cursor_before

    set_prompt_enabled(data_dir, profile_id, "t2", enabled=False)
    after_delete = _get(client, f"{_PREFIX}/dating/profile_1/prompts").json()

    assert after_delete["roles"]["text"]["count"] == 1
    assert after_delete["roles"]["text"]["next"] == "t1"
    assert text_cursor.read_bytes() == cursor_before


def test_legacy_photo_prompt_follows_library_text_cards_on_get_and_put(data_dir: Path) -> None:
    directory = _video_profile(data_dir)
    profile_id = profile_db_id(data_dir, "dating/profile_1")
    seed_text_prompt(
        data_dir,
        profile_id,
        "Текст из БД.",
        title="Первый",
        description="Описание первого",
        position=0,
    )
    seed_text_prompts(
        data_dir,
        profile_id,
        [{"id": "t2", "title": "Второй", "body": "Второй вариант.", "position": 1}],
    )
    before = _snapshot(directory)
    client = _client()
    path = f"{_PREFIX}/dating/profile_1/prompts"

    first = _get(client, path)

    assert first.status_code == 200
    body: dict[str, Any] = first.json()
    assert body["photo"] == {
        "filename": "profile_prompts:main",
        "text": "Текст из БД.",
    }
    assert body["photo"]["text"] == body["roles"]["text"]["cards"][0]["body"]

    response = client.put(
        f"{path}/text",
        json={"text": "Обновлённый текст."},
        headers=_headers(),
    )

    assert response.status_code == 200
    assert response.json() == {
        "filename": "profile_prompts:main",
        "text": "Обновлённый текст.",
    }
    assert _snapshot(directory) == before
    stored = read_text_prompt(data_dir, profile_id)
    assert stored is not None
    assert stored.title == "Первый"
    assert stored.description == "Описание первого"
    assert stored.position == 0
    assert stored.enabled is True
    assert [version.body for version in prompt_versions(data_dir, profile_id)] == [
        "Текст из БД.",
        "Обновлённый текст.",
    ]
    after = _get(client, path).json()
    canonical_after = _get(
        client,
        f"{_PREFIX}/{_canonical_id(client, 'dating/profile_1')}/prompts",
    ).json()
    assert after == canonical_after
    assert after["photo"]["text"] == "Обновлённый текст."
    assert after["photo"]["text"] == after["roles"]["text"]["cards"][0]["body"]
    assert (directory / "text_prompt.txt").read_text(encoding="utf-8") == (
        "Файловый текст карточки.\n"
    )

    repeated = client.put(
        f"{path}/text",
        json={"text": "Обновлённый текст."},
        headers=_headers(),
    )
    assert repeated.status_code == 200
    assert [version.version for version in prompt_versions(data_dir, profile_id)] == [1, 2]


def test_database_text_cards_are_served_for_posts_without_legacy_files(
    data_dir: Path,
) -> None:
    directory = _posts_profile(data_dir, "posts_2")
    (directory / "text_prompt.txt").unlink()
    (directory / "looks.yaml").unlink()
    (directory / "prompt_template.txt").unlink()
    (directory / "prompts.yaml").write_text(
        yaml.safe_dump(
            {
                "roles": {
                    "text": [
                        {"id": "legacy", "title": "Старый", "body": "Старый пост."},
                    ]
                }
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    profile_id = profile_db_id(data_dir, "dating/posts_2")
    seed_text_prompts(
        data_dir,
        profile_id,
        [
            {"id": "a", "title": "Пост А", "body": "Текст поста А.", "position": 0},
            {"id": "b", "title": "Пост Б", "body": "Текст поста Б.", "position": 1},
        ],
    )
    client = _client()

    response = _get(client, f"{_PREFIX}/dating/posts_2/prompts")

    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    assert [card["id"] for card in body["roles"]["text"]["cards"]] == ["a", "b"]
    assert body["roles"]["text"]["next"] == "a"
    assert body["photo"] == {"filename": "profile_prompts:a", "text": "Текст поста А."}
    assert body["roles"]["qa"]["count"] == 0
    assert body["roles"]["qa"]["rotation"] == "none"
    assert body["roles"]["qa"]["next"] is None
    assert body["roles"]["qa"]["message"]
    assert body["roles"]["image"]["message"]
    assert body["roles"]["video"]["message"]
    assert body["checks"] == []
    assert body["topics"] == []
    assert body["text_settings"] == {
        "writer_model": None,
        "writer_reasoning_effort": None,
        "topic_window": 50,
        "title_window": 50,
    }
    assert str(data_dir) not in response.text


def test_profile_without_db_rows_returns_empty_defaults_and_ignores_files(
    data_dir: Path,
) -> None:
    directory = _video_profile(
        data_dir,
        checks=[
            {
                "id": "yaml_only",
                "kind": "llm",
                "stage": "text",
                "prompt": "YAML prompt",
                "criteria": ("clarity",),
            }
        ],
    )
    (directory / "prompts.yaml").write_text(
        yaml.safe_dump(
            {
                "text": [{"id": "legacy", "body": "Текст из файла."}],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    client = _client()
    legacy_path = f"{_PREFIX}/dating/profile_1/prompts"
    canonical_path = f"{_PREFIX}/{_canonical_id(client, 'dating/profile_1')}/prompts"

    response = _get(client, legacy_path)
    canonical = _get(client, canonical_path)

    assert response.status_code == 200
    assert response.json() == canonical.json()
    body = response.json()
    assert body["photo"] is None
    assert body["template"]["filename"] == "prompt_template.txt"
    assert [card["id"] for card in body["cards"]] == ["c01", "c02", "c03"]
    assert body["roles"]["text"]["count"] == 0
    assert body["roles"]["text"]["rotation"] == "none"
    assert body["roles"]["text"]["next"] is None
    assert body["roles"]["text"]["cards"] == []
    assert body["roles"]["text"]["message"]
    assert body["roles"]["qa"]["count"] == 0
    assert body["roles"]["qa"]["rotation"] == "none"
    assert body["roles"]["qa"]["next"] is None
    assert body["roles"]["qa"]["cards"] == []
    assert body["roles"]["qa"]["message"]
    assert body["roles"]["video"]["count"] == 3
    assert body["roles"]["image"]["count"] == 0
    assert body["checks"] == []
    assert body["topics"] == []
    assert body["text_settings"] == {
        "writer_model": None,
        "writer_reasoning_effort": None,
        "topic_window": 50,
        "title_window": 50,
    }


def test_explicit_library_qa_card_is_served_without_database_rows(
    data_dir: Path,
) -> None:
    directory = _video_profile(data_dir)
    (directory / "prompts.yaml").write_text(
        yaml.safe_dump(
            {
                "qa": {"id": "judge", "title": "Судья", "body": "Рубрика из файла."},
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    response = _get(_client(), f"{_PREFIX}/dating/profile_1/prompts")

    assert response.status_code == 200
    body = response.json()
    assert body["checks"] == []
    qa = body["roles"]["qa"]
    assert qa["count"] == 1
    assert qa["rotation"] == "fixed"
    assert qa["next"] == "judge"
    assert qa["cards"][0]["id"] == "judge"
    assert qa["cards"][0]["title"] == "Судья"
    assert qa["cards"][0]["body"] == "Рубрика из файла."


def test_prompts_include_disabled_checks_and_tolerate_invalid_reasoning_effort(
    data_dir: Path,
) -> None:
    _video_profile(data_dir)
    profile_id = profile_db_id(data_dir, "dating/profile_1")
    seed_check(
        data_dir,
        profile_id,
        check_id="jade",
        stage="text",
        position=0,
        prompt="Промпт Jade.",
        reasoning_effort="high",
        pass_score=80,
    )
    seed_check(
        data_dir,
        profile_id,
        check_id="logic",
        stage="text",
        position=1,
        name="Логика",
        prompt="Промпт логики.",
        questions={"clarity": "Насколько ясно?"},
        rubric="Оцени ясность.",
        criteria=("clarity",),
        criteria_prompts={"clarity": "Полный критерий ясности."},
        floors={"clarity": 6},
        pass_score=75,
        reasoning_effort="low",
    )
    seed_check(
        data_dir,
        profile_id,
        check_id="disabled_check",
        stage="text",
        position=2,
        enabled=False,
        prompt="Выключенная проверка.",
        reasoning_effort=None,
    )
    seed_check(
        data_dir,
        profile_id,
        check_id="broken_effort",
        stage="text",
        position=3,
        prompt="Проверка с битым значением.",
        reasoning_effort="high",
    )
    set_raw_reasoning_effort(data_dir, profile_id, "broken_effort", "extreme")
    client = _client()

    response = _get(client, f"{_PREFIX}/dating/profile_1/prompts")

    assert response.status_code == 200
    body = response.json()
    checks = {check["id"]: check for check in body["checks"]}
    assert [check["id"] for check in body["checks"]] == [
        "jade",
        "logic",
        "disabled_check",
        "broken_effort",
    ]
    assert checks["jade"]["reasoning_effort"] == "high"
    assert checks["logic"]["reasoning_effort"] == "low"
    assert checks["logic"]["prompt"] == "Промпт логики."
    assert checks["logic"]["questions"] == {"clarity": "Насколько ясно?"}
    assert checks["logic"]["rubric"] == "Оцени ясность."
    assert checks["logic"]["criteria"] == ["clarity"]
    assert checks["logic"]["criteria_prompts"] == {"clarity": "Полный критерий ясности."}
    assert checks["logic"]["criteria_link"] == "profile.yaml#checks.logic.criteria"
    assert checks["logic"]["prompt_links"] == [
        "profile.yaml#checks.logic.prompt",
        "profile.yaml#checks.logic.questions",
        "profile.yaml#checks.logic.criteria",
        "profile.yaml#checks.logic.rubric",
    ]
    assert checks["logic"]["floors"] == {"clarity": 6}
    assert checks["logic"]["pass_score"] == 75
    assert checks["disabled_check"]["enabled"] is False
    assert checks["disabled_check"]["reasoning_effort"] is None
    assert checks["broken_effort"]["reasoning_effort"] == "extreme"
    qa = body["roles"]["qa"]
    assert qa["count"] == 3
    assert [card["id"] for card in qa["cards"]] == ["jade", "logic", "broken_effort"]
    cards = {card["id"]: card for card in qa["cards"]}
    assert cards["jade"]["body"] == "Промпт Jade."
    logic_body = cards["logic"]["body"]
    assert "Промпт логики." in logic_body
    assert "Оцени ясность." in logic_body
    assert "Вопросы: clarity: Насколько ясно?" in logic_body
    assert "Критерии: clarity: Полный критерий ясности." in logic_body
    assert "Порог прохождения: 75" in logic_body
    assert "floors: clarity 6" in logic_body
    assert "Проверка с битым значением." in cards["broken_effort"]["body"]
    assert "Порог прохождения: 80" in cards["broken_effort"]["body"]


@pytest.mark.parametrize("text", ["", "  ", "x" * 20_001])
def test_put_text_rejects_invalid_text_without_writing_the_database(
    data_dir: Path,
    text: str,
) -> None:
    directory = _video_profile(data_dir)
    profile_id = profile_db_id(data_dir, "dating/profile_1")
    seed_text_prompt(data_dir, profile_id, "Исходный текст.")
    before = _snapshot(directory)
    before_versions = prompt_versions(data_dir, profile_id)
    client = _client()

    response = client.put(
        f"{_PREFIX}/dating/profile_1/prompts/text",
        json={"text": text},
        headers=_headers(),
    )

    assert response.status_code == 422
    assert _snapshot(directory) == before
    assert prompt_versions(data_dir, profile_id) == before_versions
    stored = read_text_prompt(data_dir, profile_id)
    assert stored is not None
    assert stored.body == "Исходный текст."

    extra_field = client.put(
        f"{_PREFIX}/dating/profile_1/prompts/text",
        json={"text": "Текст", "extra": "value"},
        headers=_headers(),
    )
    assert extra_field.status_code == 422
    assert prompt_versions(data_dir, profile_id) == before_versions


def test_put_text_unknown_profile_returns_404(data_dir: Path) -> None:
    _video_profile(data_dir)
    client = _client()

    legacy = client.put(
        f"{_PREFIX}/dating/missing/prompts/text",
        json={"text": "Новый текст."},
        headers=_headers(),
    )
    canonical = client.put(
        f"{_PREFIX}/profile_999/prompts/text",
        json={"text": "Новый текст."},
        headers=_headers(),
    )

    assert legacy.status_code == 404
    assert legacy.json() == {"detail": "profile not found"}
    assert canonical.status_code == 404
    assert canonical.json() == {"detail": "profile not found"}
