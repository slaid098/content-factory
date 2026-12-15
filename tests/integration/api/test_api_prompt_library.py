"""Read-only prompt library API: roles, cards, rotation and migration."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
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


def _video_profile(data_dir: Path, name: str = "profile_1") -> Path:
    directory = make_profile(
        data_dir / PROFILES_DIR,
        f"dating/{name}",
        extra={"jade": {"rubric": "jade_rubric.txt"}},
    )
    (directory / "jade_rubric.txt").write_text(
        "МОЯ РУБРИКА: оцени сцены.\n",
        encoding="utf-8",
    )
    (directory / "text_prompt.txt").write_text("Сгенерируй текст карточки.\n", encoding="utf-8")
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
        "filename": "text_prompt.txt",
        "text": "Сгенерируй текст карточки.\n",
    }
    roles = body["roles"]
    assert list(roles) == ["text", "video", "image", "qa"]
    text = roles["text"]
    assert text["count"] == 1
    assert text["rotation"] == "round_robin"
    assert text["next"] == "text_prompt"
    assert text["cards"][0]["id"] == "text_prompt"
    assert text["cards"][0]["body"] == "Сгенерируй текст карточки.\n"
    assert text["cards"][0]["title"]
    assert text["cards"][0]["description"]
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
    assert qa["cards"][0]["body"] == "МОЯ РУБРИКА: оцени сцены."
    assert body["modifiers"] == [
        {
            "id": "negative_prompt",
            "title": "Негативный промпт",
            "description": "Исключающие слова для генерации изображения или видео",
            "body": "blurry, low quality",
        }
    ]
    assert str(data_dir) not in response.text
    assert _TOKEN not in response.text


def test_posts_prompts_load_without_unused_video_assets_and_expose_text_qa(
    data_dir: Path,
) -> None:
    directory = _posts_profile(data_dir)
    (directory / "looks.yaml").unlink()
    (directory / "prompt_template.txt").unlink()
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
        "filename": "text_prompt.txt",
        "text": "Сгенерируй текст карточки.",
    }
    roles = body["roles"]
    assert roles["text"]["count"] == 1
    assert roles["text"]["cards"][0]["body"] == "Сгенерируй текст карточки."
    assert roles["qa"]["count"] == 1
    assert roles["qa"]["cards"][0]["body"].startswith("Ты — Jade")
    assert roles["image"]["count"] == 0
    assert roles["image"]["message"]
    assert roles["video"]["count"] == 0
    assert roles["video"]["message"]


def test_prompts_reflect_text_and_video_rotation_cursors_without_writing(
    data_dir: Path,
) -> None:
    directory = _video_profile(data_dir)
    (directory / "prompts.yaml").write_text(
        yaml.safe_dump(
            {
                "text": [
                    {
                        "id": "t1",
                        "title": "Первый",
                        "description": "Первый текст",
                        "body": "Первый вариант.",
                    },
                    {
                        "id": "t2",
                        "title": "Второй",
                        "description": "Второй текст",
                        "body": "Второй вариант.",
                    },
                ]
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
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

    (directory / "prompts.yaml").write_text(
        yaml.safe_dump(
            {"text": [{"id": "t1", "title": "Первый", "body": "Первый вариант."}]},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    after_delete = _get(client, f"{_PREFIX}/dating/profile_1/prompts").json()

    assert after_delete["roles"]["text"]["count"] == 1
    assert after_delete["roles"]["text"]["next"] == "t1"
    assert text_cursor.read_bytes() == cursor_before


def test_legacy_photo_prompt_follows_library_text_cards_on_get_and_put(data_dir: Path) -> None:
    directory = _video_profile(data_dir)
    (directory / "prompts.yaml").write_text(
        yaml.safe_dump(
            {
                "roles": {
                    "text": {
                        "cards": [
                            {
                                "id": "t1",
                                "title": "Первый",
                                "body": "Текст из библиотеки.",
                            },
                            {"id": "t2", "title": "Второй", "body": "Второй вариант."},
                        ]
                    }
                }
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    client = _client()
    path = f"{_PREFIX}/dating/profile_1/prompts"

    first = _get(client, path)

    assert first.status_code == 200
    body: dict[str, Any] = first.json()
    assert body["photo"] == {
        "filename": "prompts.yaml",
        "text": "Текст из библиотеки.",
    }
    assert body["photo"]["text"] == body["roles"]["text"]["cards"][0]["body"]

    response = client.put(
        f"{path}/text",
        json={"text": "Обновлённый текст."},
        headers=_headers(),
    )

    assert response.status_code == 200
    assert response.json() == {"filename": "prompts.yaml", "text": "Обновлённый текст."}
    after = _get(client, path).json()
    assert after["photo"]["text"] == "Обновлённый текст."
    assert after["photo"]["text"] == after["roles"]["text"]["cards"][0]["body"]
    assert (directory / "text_prompt.txt").read_text(encoding="utf-8") == (
        "Сгенерируй текст карточки.\n"
    )


def test_prompts_yaml_text_cards_are_migrated_for_posts_without_legacy_text_file(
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
                        {"id": "a", "title": "Пост А", "body": "Текст поста А."},
                        {"id": "b", "title": "Пост Б", "body": "Текст поста Б."},
                    ]
                }
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    client = _client()

    response = _get(client, f"{_PREFIX}/dating/posts_2/prompts")

    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    assert [card["id"] for card in body["roles"]["text"]["cards"]] == ["a", "b"]
    assert body["roles"]["text"]["next"] == "a"
    assert body["roles"]["qa"]["count"] == 1
    assert body["roles"]["image"]["message"]
    assert body["roles"]["video"]["message"]
    assert str(data_dir) not in response.text
