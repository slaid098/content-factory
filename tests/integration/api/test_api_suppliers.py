"""Read-only supplier card API: list, detail, auth and profile binding."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.unit.common.profile_helpers import add_recipe_profile
from tests.unit.common.supplier_helpers import add_supplier

from content_factory.api.app import create_app
from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR
from content_factory.exceptions.errors import ProfileStorageError

_TOKEN = "delivery-secret"
_PREFIX = "/api/v1/production/suppliers"
_CONTENT = "/api/v1/content/profiles"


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


def test_list_suppliers_returns_the_card(data_dir: Path) -> None:
    add_supplier(data_dir, "feed", description="Тестовый поставщик")
    client = _client()

    response = _get(client, _PREFIX)

    assert response.status_code == 200
    body = response.json()
    assert list(body) == ["suppliers"]
    (supplier,) = body["suppliers"]
    assert supplier == {"id": "feed", "description": "Тестовый поставщик"}
    assert str(data_dir) not in response.text
    assert _TOKEN not in response.text


def test_supplier_without_description_returns_null(data_dir: Path) -> None:
    add_supplier(data_dir, "feed")

    body = _get(_client(), f"{_PREFIX}/feed").json()

    assert body == {"id": "feed", "description": None}


def test_get_supplier_returns_the_same_card_as_the_list(data_dir: Path) -> None:
    add_supplier(data_dir, "feed", description="Описание")
    client = _client()

    listed = _get(client, _PREFIX).json()["suppliers"][0]
    detail = _get(client, f"{_PREFIX}/feed")

    assert detail.status_code == 200
    assert detail.json() == listed


def test_get_supplier_rejects_missing_and_unsafe_ids(data_dir: Path) -> None:
    add_supplier(data_dir, "feed")
    client = _client()

    assert _get(client, f"{_PREFIX}/missing").status_code == 422
    assert _get(client, f"{_PREFIX}/bad..id").status_code == 422


def test_list_suppliers_is_empty_without_a_registry(data_dir: Path) -> None:
    response = _get(_client(), _PREFIX)

    assert response.status_code == 200
    assert response.json() == {"suppliers": []}


def test_list_skips_a_broken_supplier_directory(data_dir: Path) -> None:
    add_supplier(data_dir, "feed")
    add_supplier(data_dir, "broken")
    (data_dir / "suppliers" / "broken" / "supplier.yaml").write_text(
        "just a string\n",
        encoding="utf-8",
    )

    body = _get(_client(), _PREFIX).json()

    assert [supplier["id"] for supplier in body["suppliers"]] == ["feed"]


def test_supplier_reads_do_not_create_the_database(data_dir: Path) -> None:
    add_supplier(data_dir, "feed")

    assert _get(_client(), _PREFIX).status_code == 200

    assert not (data_dir / DB_DIR / DB_FILENAME).exists()


@pytest.mark.parametrize("path", [_PREFIX, f"{_PREFIX}/feed"])
def test_supplier_routes_require_the_token(data_dir: Path, path: str) -> None:
    add_supplier(data_dir, "feed")
    client = _client()

    assert _get(client, path, token=None).status_code == 401
    assert _get(client, path, token="wrong").status_code == 401


@pytest.mark.parametrize("path", [_PREFIX, f"{_PREFIX}/feed"])
def test_supplier_routes_without_configured_token_return_503(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    add_supplier(data_dir, "feed")
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN", raising=False)

    assert _get(_client(), path).status_code == 503


@pytest.mark.parametrize("method", ["post", "put", "delete", "patch"])
def test_supplier_api_has_no_write_operations(data_dir: Path, method: str) -> None:
    add_supplier(data_dir, "feed")
    client = _client()

    response = client.request(
        method.upper(),
        f"{_PREFIX}/feed",
        headers=_headers(),
        json={},
    )

    assert response.status_code == 405


def test_profile_detail_and_list_expose_the_claim_supplier(data_dir: Path) -> None:
    add_recipe_profile(
        data_dir,
        name="profile_1",
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {
                        "id": "claim",
                        "cube": "claim",
                        "config": {"supplier": "feed", "variant": "main"},
                    },
                    {"id": "llm_step", "cube": "llm"},
                ],
            }
        },
    )
    add_recipe_profile(
        data_dir,
        name="profile_2",
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {
                        "id": "claim",
                        "cube": "claim",
                        "config": {"supplier": "feed"},
                    },
                    {"id": "llm_step", "cube": "llm"},
                ],
            }
        },
    )
    client = _client()

    detail = _get(client, f"{_CONTENT}/dating/profile_1").json()
    without_variant = _get(client, f"{_CONTENT}/dating/profile_2").json()
    listed = {profile["name"]: profile for profile in _get(client, _CONTENT).json()["profiles"]}

    assert detail["supplier"] == {"id": "feed", "variant": "main"}
    assert detail["suppliers"] == [{"id": "feed", "variant": "main"}]
    assert without_variant["supplier"] == {"id": "feed", "variant": None}
    assert listed["profile_1"]["supplier"] == {"id": "feed", "variant": "main"}
    assert listed["profile_2"]["supplier"] == {"id": "feed", "variant": None}


def test_profile_without_a_claim_step_has_no_supplier(data_dir: Path) -> None:
    add_recipe_profile(data_dir)

    body = _get(_client(), f"{_CONTENT}/dating/profile_1").json()

    assert body["supplier"] is None
    assert body["suppliers"] == []


def test_profile_claim_config_from_a_file_exposes_the_supplier(data_dir: Path) -> None:
    directory = data_dir / PROFILES_DIR / "dating" / "profile_1"
    directory.mkdir(parents=True)
    (directory / "claim.json").write_text(
        json.dumps({"supplier": "feed", "variant": "main"}),
        encoding="utf-8",
    )
    add_recipe_profile(
        data_dir,
        name="profile_1",
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {"id": "claim", "cube": "claim", "config": {"$file": "claim.json"}},
                    {"id": "llm_step", "cube": "llm"},
                ],
            }
        },
    )
    client = _client()

    detail = _get(client, f"{_CONTENT}/dating/profile_1").json()
    listed = {profile["name"]: profile for profile in _get(client, _CONTENT).json()["profiles"]}

    assert detail["supplier"] == {"id": "feed", "variant": "main"}
    assert detail["suppliers"] == [{"id": "feed", "variant": "main"}]
    assert listed["profile_1"]["supplier"] == {"id": "feed", "variant": "main"}
    assert listed["profile_1"]["suppliers"] == [{"id": "feed", "variant": "main"}]


def test_supplier_storage_errors_map_to_500(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from content_factory.api.v1.routes import suppliers as routes

    def _fail(*_args: object, **_kwargs: object) -> object:
        raise ProfileStorageError("database is locked")

    monkeypatch.setattr(routes, "list_supplier_views", _fail)
    response = _get(_client(), _PREFIX)
    assert response.status_code == 500
    assert response.json() == {"detail": "suppliers unavailable"}

    monkeypatch.setattr(routes, "get_supplier_view", _fail)
    response = _get(_client(), f"{_PREFIX}/feed")
    assert response.status_code == 500
    assert response.json() == {"detail": "supplier unavailable"}
