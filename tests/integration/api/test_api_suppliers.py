"""Read-only supplier generation state: list, detail, auth and profile binding."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.unit.common.profile_helpers import add_recipe_profile
from tests.unit.common.supplier_helpers import add_supplier

from content_factory.api.app import create_app
from content_factory.config.settings import get_settings
from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR, SUPPLIERS_DIR
from content_factory.db.connection import connect

_TOKEN = "delivery-secret"
_PREFIX = "/api/v1/production/suppliers"
_CONTENT = "/api/v1/content/profiles"
_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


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


def _write_state(
    data_dir: Path,
    *,
    mode: str = "paused",
    target: int = 0,
    threshold: int = 0,
    pause_reason: str | None = None,
    last_error: str | None = None,
) -> None:
    """Store one generation state row of the ``feed`` supplier."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        connection.execute(
            """
            INSERT INTO gen_supplier_state
                (supplier_id, mode, target, threshold, pause_reason, last_error,
                 rent_fail_streak, updated_at)
            VALUES ('feed', ?, ?, ?, ?, ?, 0, ?)
            """,
            (mode, target, threshold, pause_reason, last_error, _NOW.isoformat()),
        )
        connection.commit()
    finally:
        connection.close()


def test_list_returns_supplier_generation_state_without_recipe_steps(
    data_dir: Path,
) -> None:
    add_supplier(
        data_dir,
        "feed",
        target=10,
        refill_at=3,
        description="Тестовый поставщик",
    )
    response = _get(_client(), _PREFIX)

    assert response.status_code == 200
    assert response.json() == {
        "suppliers": [
            {
                "id": "feed",
                "description": "Тестовый поставщик",
                "mode": "paused",
                "target": 0,
                "threshold": 0,
                "pause_reason": None,
                "last_error": None,
            }
        ]
    }


def test_supplier_state_exposes_active_mode_goal_and_threshold(data_dir: Path) -> None:
    add_supplier(data_dir, "feed")
    _write_state(
        data_dir,
        mode="active",
        target=12,
        threshold=4,
        last_error="нет баланса",
    )

    supplier = _get(_client(), f"{_PREFIX}/feed").json()

    assert supplier["mode"] == "active"
    assert supplier["target"] == 12
    assert supplier["threshold"] == 4
    assert supplier["pause_reason"] is None
    assert supplier["last_error"] == "нет баланса"


def test_supplier_state_exposes_the_forced_pause_reason(data_dir: Path) -> None:
    add_supplier(data_dir, "feed")
    _write_state(
        data_dir,
        target=8,
        threshold=2,
        pause_reason="нет баланса",
        last_error="402 Payment Required",
    )

    status = _get(_client(), f"{_PREFIX}/feed").json()

    assert status["mode"] == "paused"
    assert status["target"] == 8
    assert status["threshold"] == 2
    assert status["pause_reason"] == "нет баланса"
    assert status["last_error"] == "402 Payment Required"


def test_get_supplier_returns_the_same_supplier_as_the_list(data_dir: Path) -> None:
    add_supplier(data_dir, "feed")
    _write_state(data_dir, mode="active", target=3, threshold=1)
    client = _client()

    listed = _get(client, _PREFIX).json()["suppliers"][0]
    detail = _get(client, f"{_PREFIX}/feed")

    assert detail.status_code == 200
    assert detail.json() == listed


def test_get_supplier_rejects_missing_and_unsafe_ids(data_dir: Path) -> None:
    add_supplier(data_dir, "feed")
    client = _client()

    missing = _get(client, f"{_PREFIX}/unknown")
    unsafe = _get(client, f"{_PREFIX}/FEED")

    assert missing.status_code == 422
    assert missing.json() == {"detail": "supplier not found"}
    assert unsafe.status_code == 422
    assert unsafe.json() == {"detail": "unsafe supplier id"}


def test_list_suppliers_is_empty_without_a_registry(data_dir: Path) -> None:
    response = _get(_client(), _PREFIX)

    assert response.status_code == 200
    assert response.json() == {"suppliers": []}


def test_list_suppliers_does_not_create_the_database(data_dir: Path) -> None:
    response = _get(_client(), _PREFIX)

    assert response.status_code == 200
    assert response.json() == {"suppliers": []}
    assert not data_dir.exists() or list(data_dir.iterdir()) == []


def test_supplier_reads_do_not_create_the_database(data_dir: Path) -> None:
    add_supplier(data_dir, "feed")
    db_path = data_dir / DB_DIR / DB_FILENAME
    client = _client()

    listed = _get(client, _PREFIX)
    detail = _get(client, f"{_PREFIX}/feed")

    assert listed.status_code == 200
    assert detail.status_code == 200
    assert not db_path.exists()
    assert not db_path.parent.exists()


def test_list_skips_a_broken_supplier_directory(data_dir: Path) -> None:
    add_supplier(data_dir, "feed")
    broken = data_dir / SUPPLIERS_DIR / "broken"
    broken.mkdir(parents=True)
    (broken / "supplier.yaml").write_text("target: 0\n", encoding="utf-8")

    body = _get(_client(), _PREFIX).json()

    assert [supplier["id"] for supplier in body["suppliers"]] == ["feed"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", f"{_PREFIX}/feed/session/run"),
        ("put", f"{_PREFIX}/feed/session"),
        ("post", f"{_PREFIX}/feed/llm_step/run"),
    ],
)
def test_legacy_supplier_step_routes_are_gone(
    data_dir: Path,
    method: str,
    path: str,
) -> None:
    add_supplier(data_dir, "feed")

    response = _client().request(method, path, json={}, headers=_headers())

    assert response.status_code == 404


@pytest.mark.parametrize("path", [_PREFIX, f"{_PREFIX}/feed"])
def test_supplier_routes_require_the_token(data_dir: Path, path: str) -> None:
    add_supplier(data_dir, "feed")
    client = _client()

    missing = client.get(path)
    wrong = _get(client, path, token="wrong")

    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"
    assert wrong.status_code == 401


@pytest.mark.parametrize("path", [_PREFIX, f"{_PREFIX}/feed"])
def test_supplier_routes_are_denied_by_the_device_gate(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    add_supplier(data_dir, "feed")
    monkeypatch.setenv("CONTENT_FACTORY_DEVICE_GATE_ENABLED", "true")
    get_settings.cache_clear()

    response = _get(_client(), path)

    assert response.status_code == 403
    assert response.json() == {"detail": "device not trusted"}


def test_supplier_routes_without_configured_token_return_503(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")
    get_settings.cache_clear()
    add_supplier(data_dir, "feed")

    response = _client().get(_PREFIX, headers=_headers("any"))

    assert response.status_code == 503


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
@pytest.mark.parametrize("path", [_PREFIX, f"{_PREFIX}/feed"])
def test_supplier_api_has_no_write_operations(
    data_dir: Path,
    method: str,
    path: str,
) -> None:
    add_supplier(data_dir, "feed")

    response = _client().request(method, path, json={}, headers=_headers())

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
    assert without_variant["suppliers"] == [{"id": "feed", "variant": None}]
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
