"""Profile creation API: recipe-only contract, 201, conflict and validation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.unit.common.profile_helpers import seed_catalog
from tests.unit.generator.helpers import SHARED_WORKFLOW

from content_factory.api.app import create_app
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.services.generator.profiles import load_profile

_TOKEN = "delivery-secret"
_PREFIX = "/api/v1/content/profiles"
_GENERATION_ID = "psychology/profile_new"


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


@pytest.fixture(autouse=True)
def _catalog(data_dir: Path) -> None:
    """Profile creation accepts only themes and languages from the catalog."""
    seed_catalog(
        data_dir,
        themes=("auto", "dating", "posts", "psychology", "script", "uniq"),
        languages=("ru",),
    )


def _client() -> TestClient:
    return TestClient(create_app())


def _headers(token: str | None = _TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token is not None else {}


def _post(
    client: TestClient,
    payload: dict[str, Any],
    *,
    token: str | None = _TOKEN,
) -> httpx.Response:
    return client.post(_PREFIX, json=payload, headers=_headers(token))


def _shared_assets(data_dir: Path) -> None:
    """Create the shared font the asset writer resolves."""
    fonts = data_dir / "profiles" / "_shared" / "fonts"
    fonts.mkdir(parents=True, exist_ok=True)
    (fonts / "arialbd.ttf").write_bytes(b"font")
    workflows = data_dir / "profiles" / "_shared" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / "video_gen_workflow.json").write_text(
        json.dumps(SHARED_WORKFLOW),
        encoding="utf-8",
    )


def _video_recipe() -> dict[str, Any]:
    """Return a minimal valid video recipe."""
    return {
        "variants": {
            "main": {
                "type": "video",
                "steps": [{"id": "llm_step", "cube": "llm"}],
            }
        }
    }


def _generation_payload(**overrides: Any) -> dict[str, Any]:
    """Return a valid recipe-only shorts request."""
    payload: dict[str, Any] = {
        "profile_id": _GENERATION_ID,
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "theme": "psychology",
        "recipe": _video_recipe(),
        "width": 512,
        "height": 896,
        "looks": [
            {
                "id": "c01",
                "age": 30,
                "hair_color_text": "dark brown",
                "pose_text": "standing still",
            }
        ],
        "prompt_template": "A {age}-year-old woman, {hair_color_text}, {pose_text}.",
        "font": "arialbd.ttf",
        "text_prompt": "Сгенерируй текст карточки.",
        "audio": False,
    }
    payload.update(overrides)
    return payload


def _profile_dir(data_dir: Path, profile_id: str) -> Path:
    category, name = profile_id.split("/", 1)
    return data_dir / "profiles" / category / name


def _registry_rows(data_dir: Path) -> tuple[set[str], set[str], set[str]]:
    """Return the theme, language and profile codes stored in the database."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        themes = {
            str(row["code"]) for row in connection.execute("SELECT code FROM themes").fetchall()
        }
        languages = {
            str(row["code"]) for row in connection.execute("SELECT code FROM languages").fetchall()
        }
        profiles = {
            str(row["profile_id"])
            for row in connection.execute("SELECT profile_id FROM profiles").fetchall()
        }
    finally:
        connection.close()
    return themes, languages, profiles


def test_create_recipe_profile_returns_201_and_variants(data_dir: Path) -> None:
    _shared_assets(data_dir)

    response = _post(_client(), _generation_payload())

    assert response.status_code == 201
    body = response.json()
    assert body["id"] == "profile_1"
    assert body["canonical_id"] == "profile_1"
    assert body["legacy_id"] == _GENERATION_ID
    assert body["category"] == "psychology"
    assert body["name"] == "profile_new"
    assert body["theme"] == "psychology"
    assert body["niche"] == "psychology"
    assert body["profile_type"] == "shorts"
    assert body["method"] == "generation"
    assert body["pipeline"] == ["generation", "text", "assembly"]
    assert body["width"] == 512
    assert body["height"] == 896
    assert body["audio"] is False
    assert body["stock"] == 0
    assert str(data_dir) not in response.text
    assert _TOKEN not in response.text

    detail = _client().get(f"{_PREFIX}/{_GENERATION_ID}", headers=_headers())
    assert detail.status_code == 200
    assert detail.json()["production"] == []
    assert detail.json()["settings"]["text"]["font"] == "arialbd.ttf"
    profile = load_profile(_GENERATION_ID, data_dir / "profiles")
    assert profile.niche == "psychology"
    assert [variant.id for variant in profile.recipe_variants] == ["main"]
    assert profile.recipe_variants[0].type.value == "video"


def test_created_profile_appears_in_filters_without_stock(data_dir: Path) -> None:
    """A new theme and its profile reach the list filters before any stock."""
    _shared_assets(data_dir)
    client = _client()
    added = client.post(
        "/api/v1/content/settings/themes",
        json={"code": "fashion", "title": "Мода"},
        headers=_headers(),
    )
    assert added.status_code == 201

    empty = client.get(_PREFIX, headers=_headers())
    assert empty.status_code == 200
    assert empty.json()["profiles"] == []
    assert empty.json()["niches"] == []
    assert empty.json()["languages"] == []

    created = _post(
        client,
        _generation_payload(profile_id="fashion/profile_new", theme="fashion"),
    )
    listing = client.get(_PREFIX, headers=_headers())
    filtered = client.get(
        _PREFIX,
        params={"niche": "fashion", "language": "ru"},
        headers=_headers(),
    )

    assert created.status_code == 201
    assert created.json()["stock"] == 0
    assert listing.status_code == 200
    body = listing.json()
    assert [item["id"] for item in body["profiles"]] == ["profile_1"]
    assert body["profiles"][0]["theme"] == "fashion"
    assert body["profiles"][0]["stock"] == 0
    assert body["niches"] == ["fashion"]
    assert [language["code"] for language in body["languages"]] == ["ru"]
    assert filtered.status_code == 200
    assert [item["id"] for item in filtered.json()["profiles"]] == ["profile_1"]


@pytest.mark.parametrize(("payload_flag", "expected"), [(None, False), (True, True)])
def test_create_stores_and_returns_multi_channel(
    data_dir: Path,
    payload_flag: bool | None,
    expected: bool,
) -> None:
    _shared_assets(data_dir)
    overrides = {} if payload_flag is None else {"multi_channel": payload_flag}
    client = _client()

    created = _post(client, _generation_payload(**overrides))
    listing = client.get(_PREFIX, headers=_headers())
    detail = client.get(f"{_PREFIX}/{_GENERATION_ID}", headers=_headers())

    assert created.status_code == 201
    assert created.json()["multi_channel"] is expected
    assert listing.status_code == 200
    assert listing.json()["profiles"][0]["multi_channel"] is expected
    assert detail.status_code == 200
    assert detail.json()["multi_channel"] is expected


def test_create_rejects_explicit_null_multi_channel(data_dir: Path) -> None:
    _shared_assets(data_dir)

    response = _post(_client(), _generation_payload(multi_channel=None))

    assert response.status_code == 422
    assert not _profile_dir(data_dir, _GENERATION_ID).exists()


def test_create_defaults_to_none_title_policy(data_dir: Path) -> None:
    _shared_assets(data_dir)

    created = _post(_client(), _generation_payload())
    detail = _client().get(f"{_PREFIX}/{_GENERATION_ID}", headers=_headers())

    assert created.status_code == 201
    assert detail.status_code == 200
    assert detail.json()["settings"]["delivery"] == {
        "title_mode": "none",
        "title": None,
        "hashtags": [],
    }


def test_create_occupied_id_returns_409(data_dir: Path) -> None:
    _shared_assets(data_dir)
    client = _client()
    first = _post(client, _generation_payload())

    second = _post(client, _generation_payload())

    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json()["detail"] == "profile already exists"
    assert client.get(f"{_PREFIX}/{_GENERATION_ID}", headers=_headers()).status_code == 200


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (_generation_payload(theme="fashion"), "тема 'fashion' не добавлена"),
        (_generation_payload(language="de"), "язык 'de' не добавлен"),
    ],
)
def test_create_rejects_a_theme_or_language_outside_the_catalogs(
    data_dir: Path,
    payload: dict[str, Any],
    message: str,
) -> None:
    before = _registry_rows(data_dir)

    response = _post(_client(), payload)

    assert response.status_code == 422
    assert message in response.text
    assert not _profile_dir(data_dir, payload["profile_id"]).exists()
    assert _registry_rows(data_dir) == before


def test_create_requires_the_delivery_token(data_dir: Path) -> None:
    response = _post(_client(), _generation_payload(), token=None)

    assert response.status_code == 401
    assert not _profile_dir(data_dir, _GENERATION_ID).exists()


def test_create_returns_503_when_delivery_is_disabled(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")

    response = _post(_client(), _generation_payload())

    assert response.status_code == 503


def test_create_several_recipe_profiles(data_dir: Path) -> None:
    _shared_assets(data_dir)
    client = _client()

    first = _post(client, _generation_payload(profile_id="psychology/first"))
    second = _post(client, _generation_payload(profile_id="psychology/second"))

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["theme"] == second.json()["theme"] == "psychology"
    assert first.json()["pipeline"] == ["generation", "text", "assembly"]
    listing = client.get(_PREFIX, headers=_headers())
    assert [item["id"] for item in listing.json()["profiles"]] == [
        "profile_1",
        "profile_2",
    ]
    for name in ("first", "second"):
        assert client.get(f"{_PREFIX}/psychology/{name}", headers=_headers()).status_code == 200


@pytest.mark.parametrize("field", ["production", "generator", "params", "seed"])
def test_create_rejects_legacy_and_engine_blocks(data_dir: Path, field: str) -> None:
    _shared_assets(data_dir)
    payload = _generation_payload(**{field: [{"producer": "vast", "type": "video"}]})

    response = _post(_client(), payload)

    assert response.status_code == 422
    assert field in response.text
    assert not _profile_dir(data_dir, _GENERATION_ID).exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("engine_profile", "uniq/segment-speed-v1"),
        ("content_id", {"max_similarity": 0.4}),
        ("count", 5),
        ("frames", 119),
        ("frames_jitter", 4),
        ("fps", 24),
        ("image", "ghcr.io/slaid099/video-gen-2:ltx-2.5"),
        ("gpu", "L40S"),
        ("max_cost", 1.0),
    ],
)
def test_create_rejects_legacy_generator_fields(
    data_dir: Path,
    field: str,
    value: Any,
) -> None:
    _shared_assets(data_dir)

    response = _post(_client(), _generation_payload(**{field: value}))

    assert response.status_code == 422
    assert "legacy" in response.text
    assert not _profile_dir(data_dir, _GENERATION_ID).exists()


def test_create_rejects_the_uniqueization_method(data_dir: Path) -> None:
    _shared_assets(data_dir)
    payload = _generation_payload(
        profile_id="uniq/profile_new",
        method="uniqueization",
        pipeline=["uniq", "qc", "assembly"],
        theme="uniq",
    )

    response = _post(_client(), payload)

    assert response.status_code == 422
    assert "uniqueization" in response.text
    assert not _profile_dir(data_dir, "uniq/profile_new").exists()


@pytest.mark.parametrize("recipe", [None, {"variants": {}}, {"variants": []}])
def test_create_rejects_a_missing_or_empty_recipe(
    data_dir: Path,
    recipe: dict[str, Any] | None,
) -> None:
    _shared_assets(data_dir)

    response = _post(_client(), _generation_payload(recipe=recipe))

    assert response.status_code == 422
    assert "recipe.variants" in response.text
    assert not _profile_dir(data_dir, _GENERATION_ID).exists()


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (
            _generation_payload(profile_id="../escape/profile_new"),
            "небезопасный",
        ),
        (
            _generation_payload(profile_id="_shared/new_profile"),
            "зарезервирован",
        ),
        (
            _generation_payload(font="../arialbd.ttf"),
            "именем файла",
        ),
        (
            _generation_payload(audio=True),
            "audio",
        ),
        (
            {
                **_generation_payload(),
                "profile_type": "posts",
                "method": "generation",
            },
            "не поддержано",
        ),
    ],
)
def test_create_rejects_invalid_contract_without_a_directory(
    data_dir: Path,
    payload: dict[str, Any],
    message: str,
) -> None:
    _shared_assets(data_dir)

    response = _post(_client(), payload)

    assert response.status_code == 422
    assert message in response.text
    assert not _profile_dir(data_dir, payload["profile_id"]).exists()
    assert not [
        path for path in (data_dir / "profiles").iterdir() if path.name.startswith(".staging-")
    ]


def test_create_rejects_an_invalid_title_policy(data_dir: Path) -> None:
    _shared_assets(data_dir)
    payload = _generation_payload(delivery={"title": {"mode": "fixed"}})

    response = _post(_client(), payload)

    assert response.status_code == 422
    assert "назван" in response.text
    assert not _profile_dir(data_dir, _GENERATION_ID).exists()
