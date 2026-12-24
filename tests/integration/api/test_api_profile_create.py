"""Profile creation API: recipe-only contract, 201, conflict and validation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.unit.common.profile_helpers import seed_catalog

from content_factory.api.app import create_app
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect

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


def _recipe_payload(**overrides: Any) -> dict[str, Any]:
    """Return a valid shorts/generation recipe-only request."""
    payload: dict[str, Any] = {
        "profile_id": _GENERATION_ID,
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "text", "assembly"],
        "language": "ru",
        "theme": "psychology",
        "recipe": {
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [
                        {"id": "writer", "cube": "llm"},
                        {"id": "cards", "cube": "prompts"},
                    ],
                }
            }
        },
    }
    payload.update(overrides)
    return payload


def _profile_dir(data_dir: Path, profile_id: str) -> Path:
    category, name = profile_id.split("/", 1)
    return data_dir / "profiles" / category / name


def _no_staging(data_dir: Path) -> bool:
    """Return whether the profiles root has no staging leftovers."""
    root = data_dir / "profiles"
    return not root.exists() or not any(
        path.name.startswith(".staging-") for path in root.iterdir()
    )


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


def test_create_recipe_profile_returns_201_and_legacy_id(data_dir: Path) -> None:
    response = _post(_client(), _recipe_payload())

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
    assert body["stock"] == 0
    assert "recipe" not in body
    assert str(data_dir) not in response.text
    assert _TOKEN not in response.text

    detail = _client().get(f"{_PREFIX}/{_GENERATION_ID}", headers=_headers())
    assert detail.status_code == 200
    assert detail.json()["legacy_id"] == _GENERATION_ID
    assert "production" not in detail.json()
    assert [variant["id"] for variant in detail.json()["recipe"]["variants"]] == ["main"]
    assert detail.json()["recipe"]["variants"][0]["steps"] == [
        {"id": "writer", "cube": "llm", "work_type": "llm"},
        {"id": "cards", "cube": "prompts", "work_type": "local"},
    ]


def test_created_profile_appears_in_filters_without_stock(data_dir: Path) -> None:
    """A new theme and its profile reach the list filters before any stock."""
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
        _recipe_payload(profile_id="fashion/profile_new", theme="fashion"),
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
    overrides = {} if payload_flag is None else {"multi_channel": payload_flag}
    client = _client()

    created = _post(client, _recipe_payload(**overrides))
    listing = client.get(_PREFIX, headers=_headers())
    detail = client.get(f"{_PREFIX}/{_GENERATION_ID}", headers=_headers())

    assert created.status_code == 201
    assert created.json()["multi_channel"] is expected
    assert listing.status_code == 200
    assert listing.json()["profiles"][0]["multi_channel"] is expected
    assert detail.status_code == 200
    assert detail.json()["multi_channel"] is expected


def test_create_rejects_explicit_null_multi_channel(data_dir: Path) -> None:
    response = _post(_client(), _recipe_payload(multi_channel=None))

    assert response.status_code == 422
    assert not _profile_dir(data_dir, _GENERATION_ID).exists()


def test_create_defaults_to_none_title_policy(data_dir: Path) -> None:
    created = _post(_client(), _recipe_payload())
    detail = _client().get(f"{_PREFIX}/{_GENERATION_ID}", headers=_headers())

    assert created.status_code == 201
    assert detail.status_code == 200
    assert detail.json()["settings"]["delivery"] == {
        "title_mode": "none",
        "title": None,
        "hashtags": [],
    }


def test_create_occupied_id_returns_409(data_dir: Path) -> None:
    client = _client()
    first = _post(client, _recipe_payload())

    second = _post(client, _recipe_payload())

    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json()["detail"] == "profile already exists"
    assert client.get(f"{_PREFIX}/{_GENERATION_ID}", headers=_headers()).status_code == 200


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (_recipe_payload(theme="fashion"), "тема 'fashion' не добавлена"),
        (_recipe_payload(language="de"), "язык 'de' не добавлен"),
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
    assert not _profile_dir(data_dir, _GENERATION_ID).exists()
    assert _registry_rows(data_dir) == before


def test_create_requires_the_delivery_token(data_dir: Path) -> None:
    response = _post(_client(), _recipe_payload(), token=None)

    assert response.status_code == 401
    assert not _profile_dir(data_dir, _GENERATION_ID).exists()


def test_create_returns_503_when_delivery_is_disabled(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")

    response = _post(_client(), _recipe_payload())

    assert response.status_code == 503


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("production", [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}]),
        ("generator", {"count": 5}),
        ("engine_profile", "uniq/segment-speed-v1"),
        ("content_id", {"max_similarity": 0.5}),
        ("count", 5),
        ("width", 512),
        ("height", 896),
        ("frames", 119),
        ("fps", 24),
        ("image", "ghcr.io/slaid099/video-gen-2:ltx-2.5"),
        ("gpu", "L40S"),
        ("max_cost", 1.0),
        ("audio", False),
        ("font", "arialbd.ttf"),
        ("prompt_template", "A {age}-year-old woman."),
        ("looks", [{"id": "c01"}]),
        ("workflow", {"1": {"class_type": "x"}}),
    ],
)
def test_create_rejects_legacy_fields_without_a_directory(
    data_dir: Path,
    field: str,
    value: Any,
) -> None:
    payload = _recipe_payload(**{field: value})

    response = _post(_client(), payload)

    assert response.status_code == 422
    assert field in response.text
    assert not _profile_dir(data_dir, _GENERATION_ID).exists()
    assert _no_staging(data_dir)


def test_create_rejects_uniqueization_without_a_directory(data_dir: Path) -> None:
    payload = _recipe_payload(
        profile_id="uniq/profile_new",
        method="uniqueization",
        pipeline=["generation", "assembly"],
        theme="uniq",
    )

    response = _post(_client(), payload)

    assert response.status_code == 422
    assert "uniqueization" in response.text
    assert not _profile_dir(data_dir, "uniq/profile_new").exists()


def test_create_requires_recipe_variants(data_dir: Path) -> None:
    payload = _recipe_payload()
    payload.pop("recipe")

    response = _post(_client(), payload)

    assert response.status_code == 422
    assert "recipe" in response.text
    assert not _profile_dir(data_dir, _GENERATION_ID).exists()


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (
            _recipe_payload(profile_id="../escape/profile_new"),
            "небезопасный",
        ),
        (
            _recipe_payload(profile_id="_shared/new_profile"),
            "зарезервирован",
        ),
        (
            _recipe_payload(effects={"speed": 2}),
            "effects",
        ),
        (
            {
                **_recipe_payload(),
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
    response = _post(_client(), payload)

    assert response.status_code == 422
    assert message in response.text
    assert not _profile_dir(data_dir, payload["profile_id"]).exists()
    assert _no_staging(data_dir)


def test_create_rejects_a_broken_recipe(data_dir: Path) -> None:
    payload = _recipe_payload(
        recipe={
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [{"id": "gen", "cube": "unknown_cube"}],
                }
            }
        }
    )

    response = _post(_client(), payload)

    assert response.status_code == 422
    assert "неизвестный кубик" in response.text
    assert not _profile_dir(data_dir, _GENERATION_ID).exists()


def test_create_rejects_an_invalid_title_policy(data_dir: Path) -> None:
    payload = _recipe_payload(delivery={"title": {"mode": "fixed"}})

    response = _post(_client(), payload)

    assert response.status_code == 422
    assert "назван" in response.text
    assert not _profile_dir(data_dir, _GENERATION_ID).exists()
