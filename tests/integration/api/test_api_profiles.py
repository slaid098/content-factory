"""Profile API: listing, step settings and preview."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import time
from dataclasses import fields
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from tests.unit.common.delivery_helpers import add_title
from tests.unit.common.profile_helpers import (
    add_profile,
    add_profile_photo,
    add_profile_video,
    add_recipe_profile,
    make_programmatic_profile,
    set_profile_step,
    write_run_report,
)
from tests.unit.common.profile_text_helpers import (
    profile_db_id,
    prompt_versions,
    read_text_prompt,
    seed_check,
    seed_text_prompt,
)
from tests.unit.generator.helpers import make_profile

from content_factory.api.app import create_app
from content_factory.config.settings import get_settings as config_settings
from content_factory.constants import (
    CONFIG_DIR,
    DB_DIR,
    PREVIEW_DIR,
    PROFILES_DIR,
)
from content_factory.exceptions.errors import ProfileStorageError
from content_factory.schemas.steps.settings import StepName
from content_factory.services.generator.profiles import _OverlayStyle
from content_factory.services.profiles import get_profile, preview
from content_factory.services.profiles.registry import index_profile
from content_factory.services.profiles.views import profile_goal_step, profile_steps
from content_factory.utils import prompts

_TOKEN = "delivery-secret"
_PREFIX = "/api/v1/content/profiles"


@pytest.fixture
def data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the app at a temporary data directory and configure a token."""
    for name in (
        "CONTENT_FACTORY_DATA_DIR",
        "CONTENT_FACTORY_DELIVERY_TOKEN",
        "GENERATOR_OUTPUT_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_TOKEN", _TOKEN)
    monkeypatch.setenv("GENERATOR_OUTPUT_DIR", str(tmp_path / "generated"))
    return tmp_path


def _client() -> TestClient:
    return TestClient(create_app())


def _headers(token: str | None = _TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token is not None else {}


def _get(
    client: TestClient,
    path: str,
    *,
    token: str | None = _TOKEN,
) -> httpx.Response:
    return client.get(path, headers=_headers(token))


def _patch(
    client: TestClient,
    path: str,
    payload: dict[str, object],
    *,
    token: str | None = _TOKEN,
) -> httpx.Response:
    return client.patch(path, json=payload, headers=_headers(token))


def _put(
    client: TestClient,
    path: str,
    payload: dict[str, object],
    *,
    token: str | None = _TOKEN,
) -> httpx.Response:
    return client.put(path, json=payload, headers=_headers(token))


def _fake_extract(calls: list[Path]) -> Any:
    def extract(source: Path, target: Path) -> None:
        calls.append(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\xff\xd8frame")

    return extract


def _failed_item(error: str) -> dict[str, Any]:
    return {
        "file": "001.mp4",
        "profile": "dating/profile_1",
        "look_id": "look-1",
        "seed": 1,
        "frames": 10,
        "status": "failed",
        "error": error,
    }


def _add_uniq_recipe_profile(data_dir: Path) -> Path:
    """Create a uniqueization recipe profile with its own recipe step ids."""
    return add_recipe_profile(
        data_dir,
        "uniq",
        "shorts_ru",
        method="uniqueization",
        pipeline=["generation", "assembly"],
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {"id": "uniq_step", "cube": "uniq"},
                    {"id": "qc_step", "cube": "uniq_qc"},
                ],
            }
        },
    )


def test_list_returns_profiles_with_stock_overrides_and_last_run(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1", audio=False)
    add_profile(data_dir, "auto", "profile_2", language="en")
    add_profile_video(data_dir, "dating", "profile_1", filename="dating_profile_1_001.mp4")
    add_profile_video(data_dir, "dating", "profile_1", filename="dating_profile_1_002.mp4")
    add_profile_video(data_dir, "auto", "profile_2", language="en")
    db_path = data_dir / DB_DIR / "db.sqlite3"
    add_title(db_path, "dating_profile_1_001", "Первое название")
    add_title(db_path, "dating_profile_1_002", "Второе название")
    add_title(db_path, "auto_profile_2_run_001", "Профильное название")
    add_profile_photo(data_dir, "dating", "profile_1")
    set_profile_step(data_dir, "dating/profile_1", target=5, refill_at=1)
    write_run_report(
        data_dir / "generated",
        generated=2,
        failed=1,
        items=[_failed_item("битый кадр")],
    )

    response = _get(_client(), _PREFIX)

    assert response.status_code == 200
    body = response.json()
    assert [item["id"] for item in body["profiles"]] == [
        "profile_2",
        "profile_1",
    ]
    first, second = body["profiles"]
    assert first == {
        "id": "profile_2",
        "canonical_id": "profile_2",
        "legacy_id": "auto/profile_2",
        "category": "auto",
        "name": "profile_2",
        "language": "en",
        "language_label": "Английский",
        "niche": "auto",
        "theme": "auto",
        "title": None,
        "summary": None,
        "cards": None,
        "width": 544,
        "height": 960,
        "audio": True,
        "multi_channel": False,
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "text", "assembly"],
        "stock": 1,
        "target": 20,
        "refill_at": 2,
        "mode": "manual",
        "trip_reason": None,
        "preview_url": "/api/v1/content/profiles/profile_2/preview",
        "last_run": None,
        "outputs": ["video"],
        "number": 2,
        "deliverable": True,
        "audio_label": "да",
        "stock_summary": "1 / 20",
        "prompt_summary": "",
        "check_summary": "Clef · Jade · check_video",
        "pipeline_summary": "Генерация → Текст → Сборка",
        "facts": [
            {"label": "Тип", "value": "Шортсы · видео"},
            {"label": "Способ", "value": "Генерация"},
            {"label": "Язык", "value": "Английский (EN)"},
            {"label": "Тематика", "value": "Auto"},
            {"label": "Аудио", "value": "да"},
            {"label": "Выдача", "value": "title: generated · hashtags: 0"},
            {"label": "Промпты", "value": "видео 0 · текст 0 · QA 0"},
            {"label": "Проверки", "value": "Clef FrameChecker · Jade ≥ 80 · check_video"},
        ],
        "flow": [
            "Генерация",
            "QA видео (Clef)",
            "Текст",
            "QA текста (Jade)",
            "Сборка",
            "Названия",
        ],
        "format_options": None,
        "default_role": "text",
        "supplier": {"id": "feed", "variant": None},
        "suppliers": [{"id": "feed", "variant": None}],
        "yt": None,
    }
    assert second["stock"] == 2
    assert second["audio"] is False
    assert second["target"] == 5
    assert second["refill_at"] == 1
    assert second["mode"] == "auto"
    assert second["trip_reason"] is None
    assert second["last_run"] == {
        "status": "done",
        "finished_at": "2026-05-01T12:30:00Z",
        "generated": 2,
        "failed": 1,
        "error": "битый кадр",
    }
    assert _TOKEN not in response.text


def test_list_without_profiles_returns_empty_list_and_empty_catalog(
    data_dir: Path,
) -> None:
    response = _get(_client(), _PREFIX)

    assert response.status_code == 200
    body = response.json()
    assert body["profiles"] == []
    assert body["niches"] == []
    assert body["total"] == 0
    assert body["languages"] == []


def test_list_filters_by_language(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1", language="de")
    add_profile(data_dir, "dating", "profile_2", language="en")
    add_profile(data_dir, "auto", "profile_3", language="de", niche="auto")

    response = _get(_client(), f"{_PREFIX}?language=de")

    assert response.status_code == 200
    body = response.json()
    assert [profile["id"] for profile in body["profiles"]] == [
        "profile_3",
        "profile_1",
    ]
    assert {profile["language_label"] for profile in body["profiles"]} == {"Немецкий"}
    assert body["total"] == 3
    assert body["niches"] == ["auto", "dating"]


def test_list_filters_by_niche(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1", niche="dating")
    add_profile(data_dir, "dating", "profile_2", niche="overlay")
    add_profile(data_dir, "auto", "profile_3", niche="dating")

    response = _get(_client(), f"{_PREFIX}?niche=dating")

    assert response.status_code == 200
    assert [profile["id"] for profile in response.json()["profiles"]] == [
        "profile_3",
        "profile_1",
    ]


def test_list_combines_language_and_niche_filters(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1", language="de", niche="dating")
    add_profile(data_dir, "dating", "profile_2", language="de", niche="overlay")
    add_profile(data_dir, "auto", "profile_3", language="en", niche="dating")

    response = _get(_client(), f"{_PREFIX}?language=de&niche=dating")

    assert response.status_code == 200
    body = response.json()
    assert [profile["id"] for profile in body["profiles"]] == ["profile_1"]
    assert body["total"] == 3


def test_list_filters_by_profile_type_and_method(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    make_programmatic_profile(data_dir, "script", "posts_ru", profile_type="posts")
    add_recipe_profile(
        data_dir,
        "uniq",
        "shorts_ru",
        method="uniqueization",
        pipeline=["generation", "assembly"],
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {"id": "uniq_step", "cube": "uniq"},
                    {"id": "qc_step", "cube": "uniq_qc"},
                ],
            }
        },
    )

    catalog = _get(_client(), _PREFIX).json()
    assert [profile["id"] for profile in catalog["profiles"]] == [
        "profile_1",
        "profile_2",
        "profile_3",
    ]
    assert catalog["total"] == 3
    assert catalog["niches"] == ["dating", "script"]

    for query, expected in (
        ("profile_type=posts", ["profile_2"]),
        ("method=uniqueization", ["profile_3"]),
        ("profile_type=shorts&method=uniqueization", ["profile_3"]),
        ("profile_type=shorts", ["profile_1", "profile_3"]),
    ):
        response = _get(_client(), f"{_PREFIX}?{query}")

        assert response.status_code == 200
        body = response.json()
        assert [profile["id"] for profile in body["profiles"]] == expected
        assert body["total"] == catalog["total"]
        assert body["niches"] == catalog["niches"]
        assert body["languages"] == catalog["languages"]

    assert _get(_client(), _PREFIX).json() == catalog


def test_list_and_detail_use_the_real_jade_threshold(data_dir: Path) -> None:
    _full_profile(data_dir, extra={"jade": {"pass_score": 88}})
    client = _client()

    profile = _get(client, _PREFIX).json()["profiles"][0]
    detail = _get(client, f"{_PREFIX}/dating/profile_1").json()

    assert profile["check_summary"] == "Clef · Jade · check_video"
    assert {"label": "Проверки", "value": "Clef FrameChecker · Jade ≥ 88 · check_video"} in profile[
        "facts"
    ]
    assert detail["check_summary"] == profile["check_summary"]
    assert detail["facts"] == profile["facts"]


def test_list_script_profile_omits_clef_and_unused_jade(data_dir: Path) -> None:
    _full_profile(
        data_dir,
        method="programmatic",
        pipeline=["generation", "assembly"],
    )

    profile = _get(_client(), _PREFIX).json()["profiles"][0]

    assert profile["check_summary"] == "check_video"
    assert {"label": "Проверки", "value": "check_video"} in profile["facts"]
    assert profile["flow"] == ["Генерация", "Сборка", "Названия"]


def test_list_recipe_without_check_video_and_fixed_title_omits_them(data_dir: Path) -> None:
    _full_profile(
        data_dir,
        recipe={
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [
                        {"id": "vast", "cube": "claim"},
                        {"id": "clef", "cube": "clef"},
                    ],
                }
            }
        },
        extra={"delivery": {"title": {"mode": "fixed", "value": "Моё название"}}},
    )

    profile = _get(_client(), _PREFIX).json()["profiles"][0]

    assert profile["check_summary"] == "Clef · Jade"
    assert {"label": "Проверки", "value": "Clef FrameChecker · Jade ≥ 80"} in profile["facts"]
    assert profile["flow"] == [
        "Генерация",
        "QA видео (Clef)",
        "Текст",
        "QA текста (Jade)",
        "Сборка",
    ]
    assert {"label": "Выдача", "value": "title: fixed · hashtags: 0"} in profile["facts"]


def test_list_omits_disabled_declarative_checks_from_summary_and_qa_count(
    data_dir: Path,
) -> None:
    _full_profile(data_dir)
    add_profile(data_dir, "auto", "profile_2")
    loaded_id = profile_db_id(data_dir, "dating/profile_1")
    fallback_id = profile_db_id(data_dir, "auto/profile_2")
    seed_text_prompt(data_dir, loaded_id, "Текст из БД.")
    for profile_id in (loaded_id, fallback_id):
        seed_check(data_dir, profile_id, check_id="jade", stage="text", position=0)
        seed_check(
            data_dir,
            profile_id,
            check_id="judge_off",
            kind="llm",
            stage="text",
            position=1,
            enabled=False,
            name="Выключенный судья",
            criteria=("a",),
        )
        seed_check(
            data_dir,
            profile_id,
            check_id="judge_on",
            kind="llm",
            stage="text",
            position=2,
            enabled=True,
            name="Судья",
            criteria=("a",),
        )

    profiles = _get(_client(), _PREFIX).json()["profiles"]
    loaded = next(item for item in profiles if item["id"] == "profile_1")
    fallback = next(item for item in profiles if item["id"] == "profile_2")

    assert loaded["check_summary"] == "Clef · Jade · judge_on · check_video"
    assert {
        "label": "Проверки",
        "value": "Clef FrameChecker · Jade ≥ 80 · Судья · check_video",
    } in loaded["facts"]
    assert loaded["prompt_summary"] == "видео 3 · текст 1 · QA 2"
    assert fallback["check_summary"] == "Clef · Jade · judge_on · check_video"
    assert {
        "label": "Проверки",
        "value": "Clef FrameChecker · Jade ≥ 80 · Судья · check_video",
    } in fallback["facts"]
    assert fallback["prompt_summary"] == "QA 2"


def test_list_and_prompts_api_report_identical_role_counts(data_dir: Path) -> None:
    _full_profile(data_dir)
    profile_id = profile_db_id(data_dir, "dating/profile_1")
    seed_text_prompt(data_dir, profile_id, "Текст из БД.")
    seed_check(data_dir, profile_id, check_id="jade", stage="text", position=0)
    seed_check(
        data_dir,
        profile_id,
        check_id="logic",
        kind="llm",
        stage="text",
        position=1,
        name="Логика",
        prompt="Проверь логику.",
        criteria=("clarity",),
    )
    client = _client()

    catalog = _get(client, _PREFIX).json()["profiles"]
    profile = next(item for item in catalog if item["id"] == "profile_1")
    prompts = _get(client, f"{_PREFIX}/dating/profile_1/prompts")

    assert prompts.status_code == 200
    roles = prompts.json()["roles"]
    counts = {role: roles[role]["count"] for role in roles}
    assert profile["prompt_summary"] == "видео 3 · текст 1 · QA 2"
    assert {
        "label": "Промпты",
        "value": "видео 3 · текст 1 · QA 2",
    } in profile["facts"]
    assert counts == {"text": 1, "video": 3, "image": 0, "qa": 2}
    assert profile["default_role"] == "video"


def test_list_without_matching_profiles_keeps_total_and_catalog(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1", language="de", niche="dating")
    add_profile(data_dir, "auto", "profile_2", language="en", niche="auto")

    response = _get(_client(), f"{_PREFIX}?language=ka&niche=dating")

    assert response.status_code == 200
    body = response.json()
    assert body["profiles"] == []
    assert body["total"] == 2
    assert body["niches"] == ["auto", "dating"]
    assert [option["code"] for option in body["languages"]] == ["en", "de"]


@pytest.mark.parametrize(
    "query",
    ["language=RU", "language=ru-RU", "niche=Dating"],
)
def test_list_rejects_invalid_filter_format(data_dir: Path, query: str) -> None:
    add_profile(data_dir, "dating", "profile_1")

    response = _get(_client(), f"{_PREFIX}?{query}")

    assert response.status_code == 422


def test_list_defaults_a_profile_without_language_to_russian(data_dir: Path) -> None:
    directory = add_profile(data_dir, "dating", "profile_1")
    path = directory / "profile.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    del data["language"]
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    response = _get(_client(), _PREFIX)

    assert response.status_code == 200
    profile = response.json()["profiles"][0]
    assert profile["language"] == "ru"
    assert profile["language_label"] == "Русский"


def test_list_adds_a_profile_language_outside_the_catalog(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1", language="kaz")

    response = _get(_client(), _PREFIX)

    assert response.status_code == 200
    body = response.json()
    assert body["profiles"][0]["language_label"] == "KAZ"
    assert {"code": "kaz", "label": "KAZ"} in body["languages"]
    codes = [option["code"] for option in body["languages"]]
    assert len(set(codes)) == len(codes)


def test_list_returns_profile_title_and_summary(data_dir: Path) -> None:
    add_profile(
        data_dir,
        "dating",
        "profile_1",
        title="Знакомства для 30+",
        summary="Спокойные знакомства с акцентом на серьёзные отношения.",
    )

    response = _get(_client(), _PREFIX)

    assert response.status_code == 200
    profile = response.json()["profiles"][0]
    assert profile["title"] == "Знакомства для 30+"
    assert profile["summary"] == "Спокойные знакомства с акцентом на серьёзные отношения."


def test_list_returns_the_appearance_card_count(data_dir: Path) -> None:
    directory = add_profile(data_dir, "dating", "profile_1")
    (directory / "looks.yaml").write_text(
        yaml.safe_dump([{"age": 30}, {"age": 40}], allow_unicode=True),
        encoding="utf-8",
    )

    response = _get(_client(), _PREFIX)

    assert response.status_code == 200
    assert response.json()["profiles"][0]["cards"] == 2


def test_list_returns_null_cards_without_looks_yaml(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")

    response = _get(_client(), _PREFIX)

    assert response.status_code == 200
    assert [profile["id"] for profile in response.json()["profiles"]] == ["profile_1"]
    assert response.json()["profiles"][0]["cards"] is None


def test_list_survives_broken_looks_yaml(data_dir: Path) -> None:
    directory = add_profile(data_dir, "dating", "profile_1")
    (directory / "looks.yaml").write_text("looks: [\n", encoding="utf-8")

    response = _get(_client(), _PREFIX)

    assert response.status_code == 200
    assert [profile["id"] for profile in response.json()["profiles"]] == ["profile_1"]
    assert response.json()["profiles"][0]["cards"] is None


def test_list_does_not_change_stored_settings(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    client = _client()

    assert _get(client, _PREFIX).status_code == 200

    connection = sqlite3.connect(data_dir / DB_DIR / "db.sqlite3")
    try:
        rows = connection.execute("SELECT * FROM step_settings").fetchall()
    finally:
        connection.close()
    assert rows == []


def test_list_returns_empty_catalog_on_broken_database(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    (data_dir / DB_DIR / "db.sqlite3").write_bytes(b"not a sqlite database")

    response = _get(_client(), _PREFIX)

    assert response.status_code == 200
    assert response.json()["profiles"] == []
    assert response.json()["total"] == 0


def test_list_returns_500_on_broken_runtime_config(data_dir: Path) -> None:
    config = data_dir / CONFIG_DIR / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("generator: [\n", encoding="utf-8")

    response = _get(_client(), _PREFIX)

    assert response.status_code == 500
    assert response.json() == {"detail": "profiles unavailable"}


def test_list_skips_non_utf8_run_report(
    data_dir: Path,
    log_records: list[dict[str, Any]],
) -> None:
    add_profile(data_dir, "dating", "profile_1")
    report = write_run_report(data_dir / "generated", generated=1)
    report.write_bytes(b'{"run_id": "\xff"}')

    response = _get(_client(), _PREFIX)

    assert response.status_code == 200
    assert response.json()["profiles"][0]["last_run"] is None
    records = [record for record in log_records if record["function"] == "_read"]
    assert records[-1]["level"].name == "WARNING"
    assert records[-1]["extra"]["path"] == str(report)


def test_get_returns_one_profile(data_dir: Path) -> None:
    _full_profile(data_dir)
    add_profile_video(data_dir, "dating", "profile_1")
    add_title(
        data_dir / DB_DIR / "db.sqlite3",
        "dating_profile_1_run_001",
        "Название профиля",
    )
    response = _get(_client(), f"{_PREFIX}/dating/profile_1")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == "profile_1"
    assert body["canonical_id"] == "profile_1"
    assert body["legacy_id"] == "dating/profile_1"
    assert body["stock"] == 1
    assert body["preview_url"] == _PREFIX + "/profile_1/preview"


def test_profile_views_expose_the_virtual_generation_goal(data_dir: Path) -> None:
    add_recipe_profile(data_dir)
    _add_uniq_recipe_profile(data_dir)

    recipe = get_profile(data_dir, "dating/profile_1")
    uniq = get_profile(data_dir, "uniq/shorts_ru")

    assert profile_goal_step(recipe) is StepName.GENERATION
    assert profile_goal_step(uniq) is StepName.GENERATION
    assert StepName.GENERATION in profile_steps(recipe)
    assert profile_steps(uniq) == ("uniq_step", "qc_step", StepName.GENERATION)


def test_detail_reads_virtual_generation_settings_of_uniqueization(data_dir: Path) -> None:
    _add_uniq_recipe_profile(data_dir)
    client = _client()
    path = f"{_PREFIX}/uniq/shorts_ru"

    initial = _get(client, path)

    assert initial.status_code == 200
    assert (
        initial.json()["mode"],
        initial.json()["target"],
        initial.json()["refill_at"],
    ) == ("manual", 20, 2)

    patched = _patch(client, path, {"target": 7, "refill_at": 1})

    assert patched.status_code == 200
    assert (
        patched.json()["target"],
        patched.json()["refill_at"],
        patched.json()["mode"],
    ) == (7, 1, "manual")

    resumed = _put(
        client,
        "/api/v1/production/profiles/uniq/shorts_ru/mode",
        {"mode": "auto"},
    )

    assert resumed.status_code == 200
    detail = _get(client, path)
    assert (
        detail.json()["mode"],
        detail.json()["target"],
        detail.json()["refill_at"],
    ) == ("auto", 7, 1)


def test_get_missing_profile_returns_404(data_dir: Path) -> None:
    response = _get(_client(), f"{_PREFIX}/dating/missing")

    assert response.status_code == 404
    assert response.json() == {"detail": "profile not found"}


def test_get_broken_profile_hides_path_and_yaml(data_dir: Path) -> None:
    directory = add_profile(data_dir, "dating", "profile_1")
    (directory / "profile.yaml").write_text("width: [\nsecret: \xff\n", encoding="utf-8")

    response = _get(_client(), f"{_PREFIX}/dating/profile_1")

    assert response.status_code == 404
    assert response.json() == {"detail": "profile not found"}
    assert str(data_dir) not in response.text
    assert "profile.yaml" not in response.text
    assert "secret" not in response.text


def test_get_shared_profile_returns_404(data_dir: Path) -> None:
    fonts = data_dir / "profiles" / "_shared" / "fonts"
    fonts.mkdir(parents=True)
    (fonts / "font.ttf").write_bytes(b"font")

    response = _get(_client(), f"{_PREFIX}/_shared/fonts")

    assert response.status_code == 404
    assert response.json() == {"detail": "profile not found"}
    assert str(data_dir) not in response.text


def test_get_rejects_unsafe_profile_id(data_dir: Path) -> None:
    response = _get(_client(), f"{_PREFIX}/dating%5Cescape/profile_1")

    assert response.status_code == 422
    assert response.json() == {"detail": "unsafe profile id"}


def test_patch_switches_mode_and_keeps_the_other_values(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    client = _client()
    path = f"{_PREFIX}/dating/profile_1"

    enabled = _patch(client, path, {"mode": "auto"})
    assert enabled.status_code == 200
    assert enabled.json()["mode"] == "auto"
    assert enabled.json()["target"] == 20

    stored = _patch(client, path, {"target": 10, "refill_at": 0})
    assert stored.status_code == 200
    assert stored.json()["target"] == 10
    assert stored.json()["refill_at"] == 0
    assert stored.json()["mode"] == "auto"

    disabled = _patch(client, path, {"mode": "manual"})
    assert disabled.status_code == 200
    assert disabled.json()["mode"] == "manual"
    assert disabled.json()["target"] == 10

    rejected = _patch(client, path, {"target": None})
    assert rejected.status_code == 422


def test_list_and_detail_return_multi_channel_flag(data_dir: Path) -> None:
    _full_profile(data_dir)
    index_profile(data_dir, "dating/profile_1", multi_channel=True)
    client = _client()

    listing = _get(client, _PREFIX)
    detail = _get(client, f"{_PREFIX}/dating/profile_1")

    assert listing.status_code == 200
    assert listing.json()["profiles"][0]["multi_channel"] is True
    assert detail.status_code == 200
    assert detail.json()["multi_channel"] is True


def test_patch_rejects_multi_channel_and_keeps_settings(data_dir: Path) -> None:
    _full_profile(data_dir)
    index_profile(data_dir, "dating/profile_1", multi_channel=True)
    client = _client()
    path = f"{_PREFIX}/dating/profile_1"

    rejected = _patch(client, path, {"multi_channel": False})
    detail = _get(client, path)

    assert rejected.status_code == 422
    assert detail.status_code == 200
    assert detail.json()["multi_channel"] is True
    assert detail.json()["target"] == 20


def test_patch_returns_the_appearance_card_count(data_dir: Path) -> None:
    directory = add_profile(data_dir, "dating", "profile_1")
    (directory / "looks.yaml").write_text(
        yaml.safe_dump({"looks": [{"age": 30}, {"age": 40}]}, allow_unicode=True),
        encoding="utf-8",
    )

    response = _patch(_client(), f"{_PREFIX}/dating/profile_1", {"mode": "auto"})

    assert response.status_code == 200
    assert response.json()["cards"] == 2


def test_patch_rejects_refill_at_not_less_than_target(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    client = _client()
    path = f"{_PREFIX}/dating/profile_1"

    assert _patch(client, path, {"target": 1, "refill_at": 1}).status_code == 422
    assert _patch(client, path, {"target": 1}).status_code == 422
    valid = _patch(client, path, {"target": 1, "refill_at": 0})
    assert valid.status_code == 200
    assert valid.json()["target"] == 1
    assert valid.json()["refill_at"] == 0


@pytest.mark.parametrize(
    "payload",
    [
        {"target": 0},
        {"target": 1001},
        {"refill_at": -1},
        {"mode": None},
        {"unknown": 1},
    ],
)
def test_patch_rejects_invalid_body(data_dir: Path, payload: dict[str, object]) -> None:
    add_profile(data_dir, "dating", "profile_1")

    response = _patch(_client(), f"{_PREFIX}/dating/profile_1", payload)

    assert response.status_code == 422


def test_patch_missing_profile_returns_404(data_dir: Path) -> None:
    response = _patch(_client(), f"{_PREFIX}/dating/missing", {"mode": "auto"})

    assert response.status_code == 404


def test_patch_storage_failure_returns_500(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(data_dir, "dating", "profile_1")

    def fail(*args: object, **kwargs: object) -> None:
        raise ProfileStorageError("disk is read-only")

    monkeypatch.setattr("content_factory.services.profiles.service.write_settings", fail)

    response = _patch(_client(), f"{_PREFIX}/dating/profile_1", {"mode": "auto"})

    assert response.status_code == 500
    assert response.json() == {"detail": "profile settings write failed"}


def test_preview_returns_jpeg_and_reuses_cache(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(data_dir, "dating", "profile_1")
    add_profile_video(data_dir, "dating", "profile_1", mtime=1_000)
    calls: list[Path] = []
    monkeypatch.setattr(preview, "extract_preview", _fake_extract(calls))
    client = _client()

    first = _get(client, f"{_PREFIX}/dating/profile_1/preview")

    assert first.status_code == 200
    assert first.headers["Content-Type"] == "image/jpeg"
    assert first.headers["Cache-Control"] == "max-age=60"
    assert first.headers["X-Content-Type-Options"] == "nosniff"
    assert first.content == b"\xff\xd8frame"
    assert (data_dir / PREVIEW_DIR / "dating" / "profile_1.jpg").is_file()
    assert len(calls) == 1

    second = _get(client, f"{_PREFIX}/dating/profile_1/preview")

    assert second.status_code == 200
    assert len(calls) == 1


def test_preview_rebuilds_when_source_is_newer(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(data_dir, "dating", "profile_1")
    source = add_profile_video(data_dir, "dating", "profile_1", mtime=1_000)
    calls: list[Path] = []
    monkeypatch.setattr(preview, "extract_preview", _fake_extract(calls))
    client = _client()
    assert _get(client, f"{_PREFIX}/dating/profile_1/preview").status_code == 200
    assert len(calls) == 1

    future = time.time() + 10
    os.utime(source, (future, future))
    rebuilt = _get(client, f"{_PREFIX}/dating/profile_1/preview")

    assert rebuilt.status_code == 200
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("suffix", "media_type"),
    [
        (".jpg", "image/jpeg"),
        (".jpeg", "image/jpeg"),
        (".png", "image/png"),
        (".webp", "image/webp"),
    ],
)
def test_preview_returns_newest_photo_with_real_media_type(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
    media_type: str,
) -> None:
    add_profile(data_dir, "dating", "profile_1")
    add_profile_photo(
        data_dir,
        "dating",
        "profile_1",
        filename="dating_profile_1_old.jpg",
        mtime=1_000,
    )
    add_profile_photo(
        data_dir,
        "dating",
        "profile_1",
        filename=f"dating_profile_1_new{suffix}",
        data=b"image",
        mtime=2_000,
    )
    calls: list[Path] = []
    monkeypatch.setattr(preview, "extract_preview", _fake_extract(calls))

    response = _get(_client(), f"{_PREFIX}/dating/profile_1/preview")

    assert response.status_code == 200
    assert response.headers["Content-Type"] == media_type
    assert response.headers["Cache-Control"] == "max-age=60"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.content == b"image"
    assert calls == []
    assert not (data_dir / PREVIEW_DIR).exists()


def test_preview_prefers_video_over_a_newer_photo(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(data_dir, "dating", "profile_1")
    video = add_profile_video(data_dir, "dating", "profile_1", mtime=1_000)
    add_profile_photo(data_dir, "dating", "profile_1", mtime=3_000)
    calls: list[Path] = []
    monkeypatch.setattr(preview, "extract_preview", _fake_extract(calls))

    response = _get(_client(), f"{_PREFIX}/dating/profile_1/preview")

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "image/jpeg"
    assert response.content == b"\xff\xd8frame"
    assert calls == [video]


def test_preview_serves_photo_without_sidecar(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    add_profile_photo(data_dir, "dating", "profile_1", data=b"image", sidecar=False)

    response = _get(_client(), f"{_PREFIX}/dating/profile_1/preview")

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "image/jpeg"
    assert response.content == b"image"


def test_preview_without_media_returns_404(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")

    response = _get(_client(), f"{_PREFIX}/dating/profile_1/preview")

    assert response.status_code == 404
    assert response.json() == {"detail": "preview not found"}


def test_preview_missing_profile_returns_404(data_dir: Path) -> None:
    response = _get(_client(), f"{_PREFIX}/dating/missing/preview")

    assert response.status_code == 404
    assert response.json() == {"detail": "profile not found"}


def test_missing_profile_routes_report_profile_not_found(data_dir: Path) -> None:
    client = _client()

    for suffix in ("", "/prompts", "/preview"):
        response = _get(client, f"{_PREFIX}/dating/missing{suffix}")

        assert response.status_code == 404
        assert response.json() == {"detail": "profile not found"}


def test_preview_without_media_and_missing_profile_have_distinct_404_details(
    data_dir: Path,
) -> None:
    add_profile(data_dir, "dating", "profile_1")
    client = _client()

    empty = _get(client, f"{_PREFIX}/dating/profile_1/preview")
    missing = _get(client, f"{_PREFIX}/dating/missing/preview")

    assert empty.status_code == 404
    assert empty.json() == {"detail": "preview not found"}
    assert missing.status_code == 404
    assert missing.json() == {"detail": "profile not found"}


@pytest.mark.parametrize("suffix", ["", "/prompts", "/preview"])
def test_profile_routes_reject_unsafe_profile_id(data_dir: Path, suffix: str) -> None:
    response = _get(_client(), f"{_PREFIX}/dating%5Cescape/profile_1{suffix}")

    assert response.status_code == 422
    assert response.json() == {"detail": "unsafe profile id"}


def test_profile_with_audio_dir_loads_detail_prompts_and_preview(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = make_profile(
        data_dir / PROFILES_DIR,
        "psychology/profile_9",
        audio_dir="audio_approved",
        extra={"niche": "psychology"},
    )
    index_profile(data_dir, "psychology/profile_9")
    assert (directory / "audio_approved" / "neutral_1.mp3").is_file()
    assert not (directory / "audio").exists()
    add_profile_video(
        data_dir,
        "psychology",
        "profile_9",
        filename="psychology_profile_9_run_001.mp4",
        mtime=1_000,
    )
    calls: list[Path] = []
    monkeypatch.setattr(preview, "extract_preview", _fake_extract(calls))
    client = _client()
    base = f"{_PREFIX}/psychology/profile_9"

    detail = _get(client, base)
    prompts = _get(client, f"{base}/prompts")
    preview_response = _get(client, f"{base}/preview")

    assert detail.status_code == 200
    body = detail.json()
    assert body["id"] == "profile_9"
    assert body["canonical_id"] == "profile_9"
    assert body["legacy_id"] == "psychology/profile_9"
    assert body["settings"]["video"]["audio_tracks"] == 1
    assert prompts.status_code == 200
    assert prompts.json()["template"]["filename"] == "prompt_template.txt"
    assert preview_response.status_code == 200
    assert preview_response.headers["Content-Type"] == "image/jpeg"
    assert preview_response.content == b"\xff\xd8frame"
    assert (data_dir / PREVIEW_DIR / "psychology" / "profile_9.jpg").is_file()
    assert len(calls) == 1


def test_preview_isolates_same_name_profiles_across_categories(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for profile_id in ("psychology/profile_9", "dating/profile_9"):
        make_profile(
            data_dir / PROFILES_DIR,
            profile_id,
            extra={"niche": "common"},
        )
        index_profile(data_dir, profile_id)
    psychology_source = add_profile_video(
        data_dir,
        "psychology",
        "profile_9",
        niche="common",
        filename="psychology_profile_9_run_001.mp4",
        data=b"psychology",
        mtime=1_000,
    )
    dating_source = add_profile_video(
        data_dir,
        "dating",
        "profile_9",
        niche="common",
        filename="dating_profile_9_run_001.mp4",
        data=b"dating",
        mtime=2_000,
    )
    calls: list[Path] = []

    def extract(source_path: Path, target_path: Path) -> None:
        calls.append(source_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(source_path.read_bytes())

    monkeypatch.setattr(preview, "extract_preview", extract)
    client = _client()

    psychology = _get(client, f"{_PREFIX}/psychology/profile_9/preview")
    dating = _get(client, f"{_PREFIX}/dating/profile_9/preview")

    assert psychology.status_code == 200
    assert dating.status_code == 200
    assert psychology.content == b"psychology"
    assert dating.content == b"dating"
    assert calls == [psychology_source, dating_source]
    psychology_cache = data_dir / PREVIEW_DIR / "psychology" / "profile_9.jpg"
    dating_cache = data_dir / PREVIEW_DIR / "dating" / "profile_9.jpg"
    assert psychology_cache.read_bytes() == b"psychology"
    assert dating_cache.read_bytes() == b"dating"


def test_preview_failure_returns_503_without_stderr(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    add_profile(data_dir, "dating", "profile_1")
    add_profile_video(data_dir, "dating", "profile_1", mtime=1_000)
    add_profile_photo(data_dir, "dating", "profile_1", mtime=2_000)

    def _fail(_source: Path, _target: Path) -> None:
        raise subprocess.CalledProcessError(1, ["ffmpeg"], stderr=b"secret stderr")

    monkeypatch.setattr(preview, "extract_preview", _fail)

    response = _get(_client(), f"{_PREFIX}/dating/profile_1/preview")

    assert response.status_code == 503
    assert response.json() == {"detail": "preview unavailable"}
    assert "secret stderr" not in response.text
    records = [record for record in log_records if record["function"] == "_video_preview"]
    assert records[-1]["extra"]["stderr"] == "secret stderr"


@pytest.mark.parametrize(
    "path",
    [
        _PREFIX,
        f"{_PREFIX}/dating/profile_1",
        f"{_PREFIX}/dating/profile_1/preview",
        f"{_PREFIX}/dating/profile_1/prompts",
    ],
)
def test_profile_routes_require_token(data_dir: Path, path: str) -> None:
    response = _get(_client(), path, token=None)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_prompt_writes_require_token(data_dir: Path) -> None:
    client = _client()
    paths = [
        f"{_PREFIX}/dating/profile_1/prompts/template",
        f"{_PREFIX}/dating/profile_1/prompts/cards/c01",
        f"{_PREFIX}/dating/profile_1/prompts/text",
    ]

    for path in paths:
        assert _put(client, path, {"text": "x"}, token=None).status_code == 401


def test_patch_requires_token(data_dir: Path) -> None:
    response = _patch(
        _client(),
        f"{_PREFIX}/dating/profile_1",
        {"mode": "auto"},
        token=None,
    )

    assert response.status_code == 401


@pytest.mark.parametrize(
    "path",
    [
        _PREFIX,
        f"{_PREFIX}/dating/profile_1",
        f"{_PREFIX}/dating/profile_1/preview",
    ],
)
def test_profile_routes_without_configured_token_return_503(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")

    response = _get(_client(), path)

    assert response.status_code == 503


def _full_profile(
    data_dir: Path,
    name: str = "profile_1",
    **kwargs: Any,
) -> Path:
    """Create a fully valid profile under the runtime profiles root."""
    directory = make_profile(data_dir / PROFILES_DIR, f"dating/{name}", **kwargs)
    index_profile(data_dir, f"dating/{name}")
    return directory


def test_get_detail_returns_outputs_recipe_and_safe_settings(data_dir: Path) -> None:
    _full_profile(
        data_dir,
        width=544,
        height=960,
        extra={
            "frames": 121,
            "frames_jitter": 0,
            "fps": 25,
            "gpu": "RTX 4090",
            "max_cost": 0.35,
            "image": "video-gen:test",
        },
    )

    response = _get(_client(), f"{_PREFIX}/dating/profile_1")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == "profile_1"
    assert body["canonical_id"] == "profile_1"
    assert body["legacy_id"] == "dating/profile_1"
    assert body["cards"] == 3
    assert body["outputs"] == ["video"]
    assert "production" not in body
    assert [step["id"] for step in body["recipe"]["variants"][0]["steps"]] == [
        "vast",
        "clef",
        "mp4",
    ]
    settings = body["settings"]
    assert settings["video"] == {
        "width": 544,
        "height": 960,
        "frames": 121,
        "frames_jitter": 0,
        "fps": 25,
        "renderer": "default",
        "image": "video-gen:test",
        "audio_tracks": 1,
    }
    assert settings["rent"] == {
        "gpu": "RTX 4090",
        "max_cost": 0.35,
        "disk_space": 80,
        "gpu_ram": 30,
        "inet_down": 500,
        "inet_up_cost": 0.004,
        "inet_down_cost": 0.004,
    }
    assert settings["text"]["font"] == "arialbd.ttf"
    assert settings["text"]["negative_prompt"] == "blurry, low quality"
    assert settings["text"]["cfg"] is None
    assert set(settings["text"]["style"]) == {field.name for field in fields(_OverlayStyle)}
    assert settings["text"]["style"]["font_size"] == 0.06
    assert settings["text"]["style"]["text_color"] == "#3B2A20"
    assert settings["delivery"] == {
        "title_mode": "generated",
        "title": None,
        "hashtags": [],
    }
    assert str(data_dir) not in response.text
    assert _TOKEN not in response.text


def test_get_detail_uses_the_registry_recipe_of_a_posts_profile(
    data_dir: Path,
) -> None:
    _full_profile(
        data_dir,
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
    )

    body = _get(_client(), f"{_PREFIX}/dating/profile_1").json()

    assert body["outputs"] == ["photo"]
    assert body["recipe"]["variants"][0]["type"] == "photo"
    assert [step["id"] for step in body["recipe"]["variants"][0]["steps"]] == ["card", "image"]


def test_get_detail_exposes_read_only_recipe_variants_and_checks(data_dir: Path) -> None:
    add_recipe_profile(
        data_dir,
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {"id": "llm_step", "cube": "llm"},
                    {"id": "local_step", "cube": "prompts"},
                ],
            },
            "photo": {
                "type": "photo",
                "steps": [
                    {"id": "gen_step", "cube": "claim"},
                    {"id": "llm_step", "cube": "llm"},
                ],
            },
        },
        checks=[
            {
                "id": "check_video",
                "kind": "deterministic",
                "stage": "final",
                "name": "Видео",
                "description": "Проверка финального файла",
                "params": {"width": 1080, "height": 1920, "expect_audio": True},
            },
            {
                "id": "judge",
                "kind": "llm",
                "stage": "text",
                "name": "Судья текста",
                "description": "Оценивает хук и панч",
                "criteria": ["hook", "punch"],
                "thresholds": {"hook": 0.7},
                "floors": {"hook": 6},
                "pass_score": 80,
                "prompt": "СЕКРЕТНЫЙ ПРОМПТ НЕ ДОЛЖЕН УТЕЧЬ",
                "rubric": "СЕКРЕТНАЯ РУБРИКА",
                "questions": {"hook": "ТЕКСТ ВОПРОСА"},
                "params": {
                    "attempts": 2,
                    "prompt": "ПАРАМ ПРОМПТ",
                    "system_prompt": "СИСТЕМНЫЙ ПРОМПТ",
                    "rules": "СЕКРЕТНЫЕ ПРАВИЛА",
                    "template": "ШАБЛОН ПРОМПТА",
                    "nested": {"prompt": "ВЛОЖЕННЫЙ ПРОМПТ"},
                    "free_text": "СВОБОДНЫЙ ТЕКСТ",
                },
            },
        ],
    )

    response = _get(_client(), f"{_PREFIX}/dating/profile_1")

    assert response.status_code == 200
    body = response.json()
    assert "production" not in body
    recipe = body["recipe"]
    assert recipe["variants"] == [
        {
            "id": "main",
            "type": "video",
            "steps": [
                {"id": "llm_step", "cube": "llm", "work_type": "llm"},
                {"id": "local_step", "cube": "prompts", "work_type": "local"},
            ],
        },
        {
            "id": "photo",
            "type": "photo",
            "steps": [
                {"id": "gen_step", "cube": "claim", "work_type": "local"},
                {"id": "llm_step", "cube": "llm", "work_type": "llm"},
            ],
        },
    ]
    checks = {check["id"]: check for check in recipe["checks"]}
    assert list(checks) == ["check_video", "judge"]
    video = checks["check_video"]
    assert video["name"] == "Видео"
    assert video["kind"] == "deterministic"
    assert video["stage"] == "final"
    assert video["enabled"] is True
    assert video["description"] == "Проверка финального файла"
    assert video["params"] == {"width": 1080, "height": 1920, "expect_audio": True}
    assert video["rules"]
    judge = checks["judge"]
    assert judge["params"] == {"attempts": 2}
    assert judge["thresholds"] == {"hook": 0.7}
    assert judge["floors"] == {"hook": 6}
    assert judge["pass_score"] == 80
    assert judge["criteria"] == ["hook", "punch"]
    assert any("критерии: hook, punch" in rule for rule in judge["rules"])
    assert any("проходной балл ≥ 80" in rule for rule in judge["rules"])
    dumped = json.dumps(recipe, ensure_ascii=False)
    assert "СЕКРЕТНЫЙ ПРОМПТ" not in dumped
    assert "СЕКРЕТНАЯ РУБРИКА" not in dumped
    assert "ТЕКСТ ВОПРОСА" not in dumped
    assert "ПАРАМ ПРОМПТ" not in dumped
    assert "СИСТЕМНЫЙ ПРОМПТ" not in dumped
    assert "СЕКРЕТНЫЕ ПРАВИЛА" not in dumped
    assert "ШАБЛОН ПРОМПТА" not in dumped
    assert "ВЛОЖЕННЫЙ ПРОМПТ" not in dumped
    assert "СВОБОДНЫЙ ТЕКСТ" not in dumped
    assert str(data_dir) not in response.text
    assert _TOKEN not in response.text


def test_get_detail_recipe_reads_checks_from_recipe_steps(data_dir: Path) -> None:
    add_recipe_profile(
        data_dir,
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {"id": "llm_step", "cube": "llm"},
                    {
                        "id": "image_check",
                        "cube": "check",
                        "config": {
                            "kind": "image",
                            "image": {
                                "width": 1080,
                                "height": 1080,
                                "formats": ["png", "jpeg"],
                                "min_bytes": 1000,
                            },
                        },
                    },
                    {
                        "id": "judge_step",
                        "cube": "llm",
                        "config": {
                            "role": "judge",
                            "model": "judge-model",
                            "prompt": "СЕКРЕТ ПРОМПТА ШАГА",
                            "verdict": {
                                "scores": {"hook": {"max": 10, "floor": 6}},
                                "pass_score": 8,
                            },
                        },
                    },
                ],
            }
        },
    )

    response = _get(_client(), f"{_PREFIX}/dating/profile_1")

    assert response.status_code == 200
    checks = {check["id"]: check for check in response.json()["recipe"]["checks"]}
    assert list(checks) == ["image_check", "judge_step"]
    image = checks["image_check"]
    assert image["name"] == "image_check"
    assert image["kind"] == "deterministic"
    assert image["stage"] == "final"
    assert image["params"] == {
        "width": 1080,
        "height": 1080,
        "formats": ["png", "jpeg"],
        "min_bytes": 1000,
    }
    assert any("ширина изображения не совпадает с 1080" in rule for rule in image["rules"])
    assert any("высота изображения не совпадает с 1080" in rule for rule in image["rules"])
    assert any("формат изображения не входит в png, jpeg" in rule for rule in image["rules"])
    assert any("файл меньше 1000 байт" in rule for rule in image["rules"])
    judge = checks["judge_step"]
    assert judge["kind"] == "llm"
    assert judge["model"] == "judge-model"
    assert judge["params"]["hook_max"] == 10
    assert judge["thresholds"] == {}
    assert judge["floors"] == {"hook": 6}
    assert judge["pass_score"] == 8
    assert any("шкала: hook 0..10" in rule for rule in judge["rules"])
    assert any("минимумы: hook ≥ 6" in rule for rule in judge["rules"])
    assert any("проходной балл ≥ 8" in rule for rule in judge["rules"])
    assert not any("hook ≥ 10" in rule for rule in judge["rules"])
    dumped = json.dumps(response.json()["recipe"], ensure_ascii=False)
    assert "СЕКРЕТ ПРОМПТА ШАГА" not in dumped
    assert "prompt" not in {key for check in checks.values() for key in check["params"]}


def test_get_detail_recipe_marks_clef_step_as_clef(data_dir: Path) -> None:
    add_recipe_profile(
        data_dir,
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {
                        "id": "clef_step",
                        "cube": "clef",
                        "config": {
                            "model": "clef-model",
                            "thresholds": {"hook": 0.7},
                            "prompt": "СЕКРЕТ CLEF",
                            "questions": {"hook": "СЕКРЕТНЫЙ ВОПРОС"},
                        },
                    }
                ],
            }
        },
    )

    response = _get(_client(), f"{_PREFIX}/dating/profile_1")

    assert response.status_code == 200
    check = response.json()["recipe"]["checks"][0]
    assert check["id"] == "clef_step"
    assert check["kind"] == "clef"
    assert check["model"] == "clef-model"
    assert check["thresholds"] == {"hook": 0.7}
    assert any("пороги: hook ≥ 0.7" in rule for rule in check["rules"])
    dumped = json.dumps(response.json()["recipe"], ensure_ascii=False)
    assert "СЕКРЕТ CLEF" not in dumped
    assert "СЕКРЕТНЫЙ ВОПРОС" not in dumped


def test_get_detail_recipe_without_checks_is_empty_and_recipe_without_legacy_keys(
    data_dir: Path,
) -> None:
    add_recipe_profile(
        data_dir,
        variants={
            "main": {
                "type": "video",
                "steps": [{"id": "only_step", "cube": "llm"}],
            }
        },
    )

    response = _get(_client(), f"{_PREFIX}/profile_1")

    assert response.status_code == 200
    body = response.json()
    assert "production" not in body
    assert body["recipe"] == {
        "variants": [
            {
                "id": "main",
                "type": "video",
                "steps": [{"id": "only_step", "cube": "llm", "work_type": "llm"}],
            }
        ],
        "checks": [],
    }


def test_get_detail_recipe_merges_stored_checks_without_prompt_texts(data_dir: Path) -> None:
    add_recipe_profile(data_dir)
    seed_check(
        data_dir,
        profile_db_id(data_dir, "dating/profile_1"),
        check_id="judge_db",
        kind="llm",
        stage="text",
        name="Судья БД",
        prompt="СЕКРЕТ ИЗ БД",
        rubric="РУБРИКА ИЗ БД",
        criteria=("clarity",),
        thresholds={"clarity": 0.8},
        params={"attempts": 3},
        pass_score=85,
    )

    response = _get(_client(), f"{_PREFIX}/dating/profile_1")

    assert response.status_code == 200
    recipe = response.json()["recipe"]
    judge = next(check for check in recipe["checks"] if check["id"] == "judge_db")
    assert judge["name"] == "Судья БД"
    assert judge["params"] == {"attempts": 3}
    assert judge["thresholds"] == {"clarity": 0.8}
    assert judge["pass_score"] == 85
    dumped = json.dumps(recipe, ensure_ascii=False)
    assert "СЕКРЕТ ИЗ БД" not in dumped
    assert "РУБРИКА ИЗ БД" not in dumped


def test_get_broken_recipe_profile_returns_404_without_details(data_dir: Path) -> None:
    directory = add_recipe_profile(data_dir)
    (directory / "profile.yaml").write_text(
        "profile_type: shorts\n"
        "method: generation\n"
        "pipeline: [generation, assembly]\n"
        "language: ru\n"
        "niche: dating\n"
        "recipe:\n"
        "  variants:\n"
        "    main:\n"
        "      type: video\n"
        "      steps:\n"
        "        - id: bad_step\n"
        "          cube: missing_cube\n",
        encoding="utf-8",
    )

    response = _get(_client(), f"{_PREFIX}/dating/profile_1")

    assert response.status_code == 404
    assert response.json() == {"detail": "profile not found"}
    assert str(data_dir) not in response.text
    assert "missing_cube" not in response.text


def test_get_recipe_detail_requires_token_and_configured_token(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    client = _client()

    unauthorized = _get(client, f"{_PREFIX}/dating/profile_1", token="wrong")
    assert unauthorized.status_code == 401
    assert unauthorized.headers["www-authenticate"] == "Bearer"

    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")
    config_settings.cache_clear()
    disabled = _get(_client(), f"{_PREFIX}/dating/profile_1")
    assert disabled.status_code == 503


def test_prompts_are_stable_and_have_no_text_without_a_text_block(
    data_dir: Path,
) -> None:
    _full_profile(data_dir, pipeline=["generation", "assembly"])
    client = _client()
    path = f"{_PREFIX}/dating/profile_1/prompts"

    first = _get(client, path)
    second = _get(client, path)

    assert first.status_code == 200
    assert first.json() == second.json()
    body = first.json()
    assert body["template"]["filename"] == "prompt_template.txt"
    assert "{age}" in body["template"]["text"]
    assert [card["id"] for card in body["cards"]] == ["c01", "c02", "c03"]
    assert all(card["overridden"] is False for card in body["cards"])
    assert all("{" not in card["prompt"] for card in body["cards"])
    assert body["cards"][0]["values"]["hair_color_text"] == "dark brown"
    assert body["photo"] is None


def test_prompts_return_the_text_prompt_only_with_a_text_block(data_dir: Path) -> None:
    _full_profile(data_dir)
    seed_text_prompt(
        data_dir,
        profile_db_id(data_dir, "dating/profile_1"),
        "Текст из БД.",
    )

    body = _get(_client(), f"{_PREFIX}/dating/profile_1/prompts").json()

    assert body["photo"] == {
        "filename": "profile_prompts:main",
        "text": "Текст из БД.",
    }
    assert body["roles"]["text"]["cards"][0]["body"] == "Текст из БД."


def test_prompts_use_the_legacy_template_file_when_the_new_one_is_absent(
    data_dir: Path,
) -> None:
    directory = _full_profile(data_dir)
    (directory / "prompt_template.txt").unlink()
    (directory / "video_prompt.txt").write_text("legacy {age}", encoding="utf-8")

    body = _get(_client(), f"{_PREFIX}/dating/profile_1/prompts").json()

    assert body["template"] == {"filename": "video_prompt.txt", "text": "legacy {age}"}


def test_put_template_writes_the_used_file_and_keeps_its_mode(data_dir: Path) -> None:
    directory = _full_profile(data_dir)
    path = directory / "prompt_template.txt"
    path.chmod(0o640)
    client = _client()

    response = _put(
        client,
        f"{_PREFIX}/dating/profile_1/prompts/template",
        {"text": "new scene {age}"},
    )

    assert response.status_code == 200
    assert response.json() == {"filename": "prompt_template.txt", "text": "new scene {age}"}
    assert path.read_text(encoding="utf-8") == "new scene {age}"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert list(directory.glob(".prompt_template.txt.*.tmp")) == []
    prompts_body = _get(client, f"{_PREFIX}/dating/profile_1/prompts").json()
    assert prompts_body["template"]["text"] == "new scene {age}"


def test_put_template_updates_the_legacy_file_when_it_is_the_used_one(
    data_dir: Path,
) -> None:
    directory = _full_profile(data_dir)
    (directory / "prompt_template.txt").unlink()
    legacy = directory / "video_prompt.txt"
    legacy.write_text("legacy {age}", encoding="utf-8")

    response = _put(
        _client(),
        f"{_PREFIX}/dating/profile_1/prompts/template",
        {"text": "updated legacy"},
    )

    assert response.status_code == 200
    assert response.json() == {"filename": "video_prompt.txt", "text": "updated legacy"}
    assert legacy.read_text(encoding="utf-8") == "updated legacy"


@pytest.mark.parametrize("text", ["", "   ", "x" * 20_001])
def test_put_template_rejects_invalid_text(data_dir: Path, text: str) -> None:
    directory = _full_profile(data_dir)
    path = directory / "prompt_template.txt"
    original = path.read_text(encoding="utf-8")

    response = _put(
        _client(),
        f"{_PREFIX}/dating/profile_1/prompts/template",
        {"text": text},
    )

    assert response.status_code == 422
    assert path.read_text(encoding="utf-8") == original


def test_put_card_stores_an_override_without_rewriting_looks(data_dir: Path) -> None:
    directory = _full_profile(data_dir)
    looks_path = directory / "looks.yaml"
    looks_before = looks_path.read_bytes()
    client = _client()

    response = _put(
        client,
        f"{_PREFIX}/dating/profile_1/prompts/cards/c01",
        {"text": "custom {age} {day|evening}"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "id": "c01",
        "prompt": "custom {age} {day|evening}",
        "overridden": True,
    }
    assert looks_path.read_bytes() == looks_before
    overrides = yaml.safe_load((directory / prompts.OVERRIDES_FILENAME).read_text(encoding="utf-8"))
    assert overrides == {"prompts": {"c01": "custom {age} {day|evening}"}}
    body = _get(client, f"{_PREFIX}/dating/profile_1/prompts").json()
    assert body["cards"][0]["overridden"] is True
    assert body["cards"][0]["prompt"] == "custom {age} {day|evening}"
    assert body["cards"][1]["overridden"] is False


def test_put_card_with_empty_text_removes_the_override(data_dir: Path) -> None:
    directory = _full_profile(data_dir)
    client = _client()
    path = f"{_PREFIX}/dating/profile_1/prompts/cards/c01"
    assert _put(client, path, {"text": "custom"}).status_code == 200

    cleared = _put(client, path, {"text": "   "})

    assert cleared.status_code == 200
    assert cleared.json()["id"] == "c01"
    assert cleared.json()["overridden"] is False
    assert cleared.json()["prompt"] != "custom"
    assert "{" not in cleared.json()["prompt"]
    overrides = yaml.safe_load((directory / prompts.OVERRIDES_FILENAME).read_text(encoding="utf-8"))
    assert overrides == {"prompts": {}}


def test_put_card_unknown_look_returns_404_and_writes_nothing(data_dir: Path) -> None:
    directory = _full_profile(data_dir)

    response = _put(
        _client(),
        f"{_PREFIX}/dating/profile_1/prompts/cards/c99",
        {"text": "custom"},
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "profile not found"}
    assert not (directory / prompts.OVERRIDES_FILENAME).exists()


def test_put_text_writes_the_main_database_card_and_keeps_files(data_dir: Path) -> None:
    directory = _full_profile(data_dir)
    profile_id = profile_db_id(data_dir, "dating/profile_1")
    path = directory / "text_prompt.txt"
    path.chmod(0o640)
    before_text = path.read_text(encoding="utf-8")
    client = _client()

    response = _put(
        client,
        f"{_PREFIX}/dating/profile_1/prompts/text",
        {"text": "Новый текст карточки."},
    )

    assert response.status_code == 200
    assert response.json() == {
        "filename": "profile_prompts:main",
        "text": "Новый текст карточки.",
    }
    assert path.read_text(encoding="utf-8") == before_text
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert not (directory / "prompts.yaml").exists()
    stored = read_text_prompt(data_dir, profile_id)
    assert stored is not None
    assert stored.position == 0
    assert stored.enabled is True
    assert stored.body == "Новый текст карточки."
    assert [version.body for version in prompt_versions(data_dir, profile_id)] == [
        "Новый текст карточки."
    ]

    repeated = _put(
        client,
        f"{_PREFIX}/dating/profile_1/prompts/text",
        {"text": "Новый текст карточки."},
    )
    assert repeated.status_code == 200
    assert [version.version for version in prompt_versions(data_dir, profile_id)] == [1]

    changed = _put(
        client,
        f"{_PREFIX}/profile_1/prompts/text",
        {"text": "Ещё один текст."},
    )
    assert changed.status_code == 200
    assert changed.json() == {
        "filename": "profile_prompts:main",
        "text": "Ещё один текст.",
    }
    assert [version.body for version in prompt_versions(data_dir, profile_id)] == [
        "Новый текст карточки.",
        "Ещё один текст.",
    ]
    prompts_body = _get(client, f"{_PREFIX}/dating/profile_1/prompts").json()
    assert prompts_body["photo"]["text"] == "Ещё один текст."
    assert prompts_body["roles"]["text"]["cards"][0]["body"] == "Ещё один текст."


def test_put_text_works_without_a_text_block_and_creates_main(data_dir: Path) -> None:
    _full_profile(data_dir, pipeline=["generation", "assembly"])
    profile_id = profile_db_id(data_dir, "dating/profile_1")
    client = _client()

    response = _put(
        client,
        f"{_PREFIX}/dating/profile_1/prompts/text",
        {"text": "Новый текст карточки."},
    )

    assert response.status_code == 200
    assert response.json() == {
        "filename": "profile_prompts:main",
        "text": "Новый текст карточки.",
    }
    stored = read_text_prompt(data_dir, profile_id)
    assert stored is not None
    assert stored.position == 0
    body = _get(client, f"{_PREFIX}/dating/profile_1/prompts").json()
    assert body["photo"] is None
    assert body["roles"]["text"]["cards"][0]["id"] == "main"
    assert body["roles"]["text"]["cards"][0]["body"] == "Новый текст карточки."


@pytest.mark.parametrize("text", ["", "  ", "x" * 20_001])
def test_put_text_rejects_invalid_text(data_dir: Path, text: str) -> None:
    _full_profile(data_dir)
    profile_id = profile_db_id(data_dir, "dating/profile_1")
    seed_text_prompt(data_dir, profile_id, "Исходный текст.")
    before_versions = prompt_versions(data_dir, profile_id)

    response = _put(
        _client(),
        f"{_PREFIX}/dating/profile_1/prompts/text",
        {"text": text},
    )

    assert response.status_code == 422
    assert prompt_versions(data_dir, profile_id) == before_versions
    stored = read_text_prompt(data_dir, profile_id)
    assert stored is not None
    assert stored.body == "Исходный текст."


def test_put_text_unknown_profile_returns_404_without_writing(data_dir: Path) -> None:
    _full_profile(data_dir)
    client = _client()

    legacy = _put(
        client,
        f"{_PREFIX}/dating/missing/prompts/text",
        {"text": "Новый текст."},
    )
    canonical = _put(
        client,
        f"{_PREFIX}/profile_999/prompts/text",
        {"text": "Новый текст."},
    )

    assert legacy.status_code == 404
    assert canonical.status_code == 404


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("production", [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}]),
        ("generator", {"count": 5}),
        ("engine_profile", "uniq/segment-speed-v1"),
        ("content_id", {"max_similarity": 0.5}),
    ],
)
def test_recipe_profile_with_a_legacy_key_is_hidden_from_list_and_detail(
    data_dir: Path,
    key: str,
    value: object,
) -> None:
    add_recipe_profile(data_dir, "dating", "profile_1")
    directory = add_recipe_profile(data_dir, "dating", "profile_2")
    path = directory / "profile.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data[key] = value
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    client = _client()

    listing = _get(client, _PREFIX)
    detail = _get(client, f"{_PREFIX}/dating/profile_2")
    canonical = _get(client, f"{_PREFIX}/profile_2")

    assert listing.status_code == 200
    assert [item["legacy_id"] for item in listing.json()["profiles"]] == ["dating/profile_1"]
    assert detail.status_code == 404
    assert canonical.status_code == 404


def test_get_recipe_only_uniqueization_profile_returns_its_recipe(data_dir: Path) -> None:
    """A recipe-only uniqueization profile is listed and opens by detail."""
    add_recipe_profile(
        data_dir,
        "uniq",
        "shorts_ru",
        method="uniqueization",
        pipeline=["generation", "assembly"],
        recipe={
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [{"id": "uniq_step", "cube": "uniq"}],
                }
            }
        },
    )
    client = _client()

    listing = _get(client, _PREFIX)
    detail = _get(client, f"{_PREFIX}/uniq/shorts_ru")

    assert listing.status_code == 200
    assert [item["id"] for item in listing.json()["profiles"]] == ["profile_1"]
    assert detail.status_code == 200
    body = detail.json()
    assert body["id"] == "profile_1"
    assert body["method"] == "uniqueization"
    assert "production" not in body
    assert "content_id" not in body
    assert "engine_profile" not in body
    assert "uniq_output_dir" not in body
    assert [variant["id"] for variant in body["recipe"]["variants"]] == ["main"]
    assert body["recipe"]["variants"][0]["steps"] == [
        {"id": "uniq_step", "cube": "uniq", "work_type": "local"}
    ]
