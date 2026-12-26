"""Read-only supplier API: list, detail, status, auth and profile binding."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.unit.common.profile_helpers import add_recipe_profile
from tests.unit.common.supplier_helpers import add_supplier, make_variant

from content_factory.api.app import create_app
from content_factory.config.settings import get_settings
from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR, SUPPLIERS_DIR
from content_factory.db.connection import connect
from content_factory.db.raw_pool import insert_raw_item
from content_factory.db.steps import upsert_settings, upsert_state
from content_factory.schemas.steps.settings import StepMode, StepSettings, StepState
from content_factory.services.cubes.runner import EnqueueItem, enqueue_items
from content_factory.services.suppliers.registry import get_supplier

_TOKEN = "delivery-secret"
_PREFIX = "/api/v1/production/suppliers"
_CONTENT = "/api/v1/content/profiles"
_OWNER = "supplier/feed"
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


def _llm_config() -> dict[str, Any]:
    """Return a writer prompt the view must expose without a write API."""
    return {
        "role": "generate",
        "model": "writer-model",
        "system": "Пиши по-русски",
        "prompt": "Подпись к {media}",
    }


def _variants(supplier_id: str = "feed") -> dict[str, Any]:
    """Return a video and a photo variant sharing the writer step."""
    steps = [
        {"id": "llm_step", "cube": "llm", "inputs": {}, "config": _llm_config()},
        {"id": "local_step", "cube": "prompts", "inputs": {}, "config": {}},
    ]
    return {
        "main": make_variant(
            supplier_id,
            variant_id="main",
            content_type="video",
            steps=[
                *steps,
                {
                    "id": "stash",
                    "cube": "stash",
                    "inputs": {},
                    "config": {"supplier_id": supplier_id, "type": "video"},
                },
            ],
        ),
        "photo": make_variant(
            supplier_id,
            variant_id="photo",
            content_type="photo",
            steps=[
                {"id": "llm_step", "cube": "llm", "inputs": {}, "config": _llm_config()},
                {
                    "id": "stash",
                    "cube": "stash",
                    "inputs": {},
                    "config": {"supplier_id": supplier_id, "type": "photo"},
                },
            ],
        ),
    }


def _connection(data_dir: Path) -> Any:
    return connect(data_dir / DB_DIR / DB_FILENAME)


def _add_raw(data_dir: Path, count: int) -> list[str]:
    """Insert unclaimed raw video items of the ``main`` variant."""
    connection = _connection(data_dir)
    ids: list[str] = []
    try:
        for index in range(count):
            raw_id = f"feed-main-{index}"
            insert_raw_item(
                connection,
                raw_id=raw_id,
                supplier_id="feed",
                variant_id="main",
                content_type="video",
                path=f"raw/feed/main/{raw_id}.mp4",
                meta={},
                now=_NOW,
            )
            ids.append(raw_id)
        connection.commit()
    finally:
        connection.close()
    return ids


def _claim_raw(data_dir: Path, raw_id: str) -> None:
    connection = _connection(data_dir)
    try:
        connection.execute(
            """
            INSERT INTO raw_claims
                (raw_id, profile_id, variant_id, item_key, claim_index, created_at)
            VALUES (?, 'dating/profile_1', 'main', ?, 0, ?)
            """,
            (raw_id, f"claim-{raw_id}", _NOW.isoformat()),
        )
        connection.commit()
    finally:
        connection.close()


def _enqueue_pending(data_dir: Path) -> None:
    """Queue one refill item of the ``main`` variant as the refill would."""
    supplier = get_supplier(data_dir, "feed")
    connection = _connection(data_dir)
    try:
        enqueue_items(
            connection,
            _OWNER,
            list(supplier.variants.values()),
            [EnqueueItem(item_key="refill-000001", inputs={})],
            _NOW,
            selected_variants=["main"],
        )
        connection.commit()
    finally:
        connection.close()


def _set_manual_step(data_dir: Path, step: str = "llm_step") -> None:
    connection = _connection(data_dir)
    try:
        upsert_settings(
            connection,
            StepSettings(
                profile_id=_OWNER,
                step=step,
                mode=StepMode.MANUAL,
                target=0,
                refill_at=0,
                limit=1,
                max_errors=3,
                max_idle_ticks=3,
            ),
            _NOW.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()


def _trip_step(data_dir: Path, step: str = "llm_step") -> None:
    connection = _connection(data_dir)
    try:
        upsert_state(
            connection,
            _OWNER,
            step,
            StepState(
                error_streak=3,
                idle_ticks=0,
                last_tick_at=_NOW.isoformat(),
                last_success_at=None,
                last_progress_at=None,
                tripped_at=_NOW.isoformat(),
                trip_reason="3 ошибки подряд",
            ),
            _NOW.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()


def test_list_suppliers_returns_variants_prompts_and_status(data_dir: Path) -> None:
    add_supplier(
        data_dir,
        "feed",
        target=10,
        refill_at=3,
        description="Тестовый поставщик",
        variants=_variants(),
    )
    client = _client()

    response = _get(client, _PREFIX)

    assert response.status_code == 200
    body = response.json()
    assert list(body) == ["suppliers"]
    (supplier,) = body["suppliers"]
    assert supplier["id"] == "feed"
    assert supplier["description"] == "Тестовый поставщик"
    assert supplier["target"] == 10
    assert supplier["refill_at"] == 3
    assert [variant["id"] for variant in supplier["variants"]] == ["main", "photo"]
    assert [variant["type"] for variant in supplier["variants"]] == ["video", "photo"]
    steps = supplier["variants"][0]["steps"]
    assert [(step["id"], step["cube"], step["work_type"]) for step in steps] == [
        ("llm_step", "llm", "llm"),
        ("local_step", "prompts", "local"),
        ("stash", "stash", "local"),
    ]
    assert steps[0]["config"] == _llm_config()
    status = supplier["status"]
    assert status["mode"] == "auto"
    assert status["trip_reason"] is None
    assert [step["step"] for step in status["steps"]] == [
        "llm_step",
        "local_step",
        "stash",
    ]
    assert {step["step"]: step["mode"] for step in status["steps"]} == {
        "llm_step": "auto",
        "local_step": "auto",
        "stash": "auto",
    }
    assert status["variants"] == [
        {"variant_id": "main", "type": "video", "raw": 0, "claimed": 0, "pending": 0},
        {"variant_id": "photo", "type": "photo", "raw": 0, "claimed": 0, "pending": 0},
    ]
    assert str(data_dir) not in response.text
    assert _TOKEN not in response.text


def test_supplier_status_counts_raw_claim_pending_and_manual_trip(data_dir: Path) -> None:
    add_supplier(data_dir, "feed", target=3, refill_at=1, variants=_variants())
    raw_ids = _add_raw(data_dir, 3)
    _claim_raw(data_dir, raw_ids[0])
    _enqueue_pending(data_dir)
    _set_manual_step(data_dir)
    _trip_step(data_dir)

    status = _get(_client(), f"{_PREFIX}/feed").json()["status"]

    assert status["mode"] == "manual"
    assert status["trip_reason"] == "3 ошибки подряд"
    assert {step["step"]: step["mode"] for step in status["steps"]}["llm_step"] == "manual"
    assert status["variants"] == [
        {"variant_id": "main", "type": "video", "raw": 2, "claimed": 1, "pending": 1},
        {"variant_id": "photo", "type": "photo", "raw": 0, "claimed": 0, "pending": 0},
    ]


def test_get_supplier_returns_the_same_supplier_as_the_list(data_dir: Path) -> None:
    add_supplier(data_dir, "feed", variants=_variants())
    client = _client()

    listed = _get(client, _PREFIX).json()["suppliers"][0]
    detail = _get(client, f"{_PREFIX}/feed")

    assert detail.status_code == 200
    assert detail.json() == listed


def test_get_supplier_rejects_missing_and_unsafe_ids(data_dir: Path) -> None:
    add_supplier(data_dir, "feed", variants=_variants())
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
    add_supplier(data_dir, "feed", variants=_variants())
    db_path = data_dir / DB_DIR / DB_FILENAME
    client = _client()

    listed = _get(client, _PREFIX)
    detail = _get(client, f"{_PREFIX}/feed")

    assert listed.status_code == 200
    assert detail.status_code == 200
    assert not db_path.exists()
    assert not db_path.parent.exists()


def test_list_skips_a_broken_supplier_directory(data_dir: Path) -> None:
    add_supplier(data_dir, "feed", variants=_variants())
    broken = data_dir / SUPPLIERS_DIR / "broken"
    broken.mkdir(parents=True)
    (broken / "supplier.yaml").write_text("target: 0\n", encoding="utf-8")

    body = _get(_client(), _PREFIX).json()

    assert [supplier["id"] for supplier in body["suppliers"]] == ["feed"]


def test_supplier_view_resolves_prompt_files_of_the_recipe(data_dir: Path) -> None:
    variants = {
        "main": make_variant(
            "feed",
            variant_id="main",
            content_type="video",
            steps=[
                {
                    "id": "llm_step",
                    "cube": "llm",
                    "inputs": {},
                    "config": {"$file": "writer.json"},
                },
                {
                    "id": "stash",
                    "cube": "stash",
                    "inputs": {},
                    "config": {"supplier_id": "feed", "type": "video"},
                },
            ],
        )
    }
    directory = add_supplier(data_dir, "feed", variants=variants)
    (directory / "writer.json").write_text(
        json.dumps({"prompt": "Подпись из файла", "system": "Система"}),
        encoding="utf-8",
    )

    steps = _get(_client(), f"{_PREFIX}/feed").json()["variants"][0]["steps"]

    assert steps[0]["config"] == {"prompt": "Подпись из файла", "system": "Система"}


@pytest.mark.parametrize("path", [_PREFIX, f"{_PREFIX}/feed"])
def test_supplier_routes_require_the_token(data_dir: Path, path: str) -> None:
    add_supplier(data_dir, "feed", variants=_variants())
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
    add_supplier(data_dir, "feed", variants=_variants())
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
    add_supplier(data_dir, "feed", variants=_variants())

    response = _client().get(_PREFIX, headers=_headers("any"))

    assert response.status_code == 503


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
@pytest.mark.parametrize("path", [_PREFIX, f"{_PREFIX}/feed"])
def test_supplier_api_has_no_write_operations(
    data_dir: Path,
    method: str,
    path: str,
) -> None:
    add_supplier(data_dir, "feed", variants=_variants())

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
