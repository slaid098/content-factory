"""Production step API: listing, mode switching and guard reset."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.unit.common.profile_helpers import add_profile, set_profile_step

from content_factory.api.app import create_app
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.steps import get_state, upsert_state
from content_factory.schemas.steps.settings import StepMode, StepName, StepState

_TOKEN = "delivery-secret"
_PREFIX = "/api/v1/production/steps"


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


def _get(client: TestClient, token: str | None = _TOKEN) -> httpx.Response:
    return client.get(_PREFIX, headers=_headers(token))


def _put(
    client: TestClient,
    path: str,
    payload: dict[str, object],
    *,
    token: str | None = _TOKEN,
) -> httpx.Response:
    return client.put(path, json=payload, headers=_headers(token))


def _post(client: TestClient, path: str, *, token: str | None = _TOKEN) -> httpx.Response:
    return client.post(path, headers=_headers(token))


def _view(profile_id: str = "dating/profile_1") -> dict[str, Any]:
    return {
        "profile_id": profile_id,
        "step": "generation",
        "mode": "manual",
        "target": 20,
        "refill_at": 2,
        "limit": 1,
        "error_streak": 0,
        "idle_ticks": 0,
        "tripped_at": None,
        "trip_reason": None,
        "last_success_at": None,
    }


def _queue_view(profile_id: str, step: str) -> dict[str, Any]:
    return {
        **_view(profile_id),
        "step": step,
        "mode": "auto",
        "limit": 5,
    }


def _uniq_view(profile_id: str) -> dict[str, Any]:
    return {
        **_view(profile_id),
        "step": "uniq",
        "mode": "manual",
        "limit": 1,
    }


def test_list_returns_every_profile_with_defaults(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    add_profile(data_dir, "auto", "profile_2")
    set_profile_step(data_dir, "dating/profile_1", target=5, refill_at=1)

    response = _get(_client())

    assert response.status_code == 200
    assert response.json() == {
        "steps": [
            _view("auto/profile_2"),
            _queue_view("auto/profile_2", "text"),
            _queue_view("auto/profile_2", "assembly"),
            _uniq_view("auto/profile_2"),
            {
                **_view("dating/profile_1"),
                "mode": "auto",
                "target": 5,
                "refill_at": 1,
            },
            _queue_view("dating/profile_1", "text"),
            _queue_view("dating/profile_1", "assembly"),
            _uniq_view("dating/profile_1"),
        ]
    }


def test_put_switches_the_mode_and_keeps_the_settings(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    set_profile_step(data_dir, "dating/profile_1", target=5, refill_at=1)

    response = _put(
        _client(),
        f"{_PREFIX}/dating/profile_1/generation",
        {"mode": "manual"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "manual"
    assert body["target"] == 5
    assert _get(_client()).json()["steps"][0]["mode"] == "manual"


def test_put_switches_only_the_selected_uniq_profile(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    add_profile(data_dir, "dating", "profile_2")

    response = _put(
        _client(),
        f"{_PREFIX}/dating/profile_1/uniq",
        {"mode": "auto"},
    )

    assert response.status_code == 200
    assert response.json()["step"] == "uniq"
    assert response.json()["mode"] == "auto"
    modes = {
        (item["profile_id"], item["step"]): item["mode"] for item in _get(_client()).json()["steps"]
    }
    assert modes["dating/profile_1", "uniq"] == "auto"
    assert modes["dating/profile_2", "uniq"] == "manual"


def test_put_unknown_step_returns_422(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")

    response = _put(_client(), f"{_PREFIX}/dating/profile_1/rendering", {"mode": "auto"})

    assert response.status_code == 422


@pytest.mark.parametrize("payload", [{"mode": "paused"}, {"mode": None}, {"unknown": 1}])
def test_put_rejects_an_invalid_body(
    data_dir: Path,
    payload: dict[str, object],
) -> None:
    add_profile(data_dir, "dating", "profile_1")

    response = _put(_client(), f"{_PREFIX}/dating/profile_1/generation", payload)

    assert response.status_code == 422


def test_put_rejects_an_unsafe_profile_id(data_dir: Path) -> None:
    response = _put(
        _client(),
        f"{_PREFIX}/dating%5Cescape/profile_1/generation",
        {"mode": "auto"},
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "unsafe profile id"}


def test_put_missing_profile_returns_422(data_dir: Path) -> None:
    response = _put(_client(), f"{_PREFIX}/dating/missing/generation", {"mode": "auto"})

    assert response.status_code == 422
    assert response.json() == {"detail": "profile not found"}


def test_reset_returns_the_step_to_auto_and_clears_the_guard(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    set_profile_step(
        data_dir,
        "dating/profile_1",
        mode=StepMode.MANUAL,
        target=5,
        refill_at=1,
    )
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_state(
            connection,
            "dating/profile_1",
            StepName.GENERATION,
            StepState(
                3, 6, "2026-11-24T12:00:00+00:00", None, None, "2026-11-24T12:00:00+00:00", "стоп"
            ),
            "2026-11-24T12:00:00+00:00",
        )
        connection.commit()
    finally:
        connection.close()

    response = _post(_client(), f"{_PREFIX}/dating/profile_1/generation/reset")

    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "auto"
    assert body["target"] == 5
    assert body["error_streak"] == 0
    assert body["idle_ticks"] == 0
    assert body["tripped_at"] is None
    assert body["trip_reason"] is None
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert get_state(connection, "dating/profile_1", StepName.GENERATION) == StepState(
            0, 0, None, None, None, None, None
        )
    finally:
        connection.close()


def test_reset_missing_profile_returns_422(data_dir: Path) -> None:
    response = _post(_client(), f"{_PREFIX}/dating/missing/generation/reset")

    assert response.status_code == 422
    assert response.json() == {"detail": "profile not found"}


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("get", _PREFIX, None),
        ("put", f"{_PREFIX}/dating/profile_1/generation", {"mode": "auto"}),
        ("post", f"{_PREFIX}/dating/profile_1/generation/reset", None),
    ],
)
def test_step_routes_require_the_token(
    data_dir: Path,
    method: str,
    path: str,
    payload: dict[str, object] | None,
) -> None:
    add_profile(data_dir, "dating", "profile_1")
    client = _client()

    response = client.request(method, path, json=payload, headers=_headers(None))

    assert response.status_code == 401


def test_step_routes_without_a_configured_token_return_503(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(data_dir, "dating", "profile_1")
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")

    assert _get(_client()).status_code == 503
