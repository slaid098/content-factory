"""Recipe step controls and manual run endpoint."""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.unit.common.profile_helpers import add_profile, add_recipe_profile

from content_factory.api.app import create_app
from content_factory.config.settings import get_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import OperationalError
from content_factory.db.steps import get_settings as read_step_settings
from content_factory.db.steps import get_state, upsert_settings, upsert_state
from content_factory.exceptions.errors import ConfigError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.steps.settings import (
    EMPTY_STATE,
    StepMode,
    StepSettings,
    StepState,
)

step_service = import_module("content_factory.services.steps.service")
steps_routes = import_module("content_factory.api.v1.routes.steps")

_TOKEN = "delivery-secret"
_PREFIX = "/api/v1/production/steps"
_CONFIG = GeneratorConfig(target=20, refill_at=2)
_NOW = "2026-11-24T12:00:00+00:00"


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


def test_list_returns_recipe_steps_with_work_type_defaults(data_dir: Path) -> None:
    add_recipe_profile(
        data_dir,
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {"id": "gen_step", "cube": "comfy"},
                    {"id": "llm_step", "cube": "llm"},
                    {"id": "local_step", "cube": "prompts"},
                ],
            }
        },
    )

    response = _get(_client())

    assert response.status_code == 200
    steps = response.json()["steps"]
    assert [(item["profile_id"], item["step"]) for item in steps] == [
        ("profile_1", "gen_step"),
        ("profile_1", "llm_step"),
        ("profile_1", "local_step"),
    ]
    assert [(item["mode"], item["limit"], item["target"], item["refill_at"]) for item in steps] == [
        ("manual", 1, 0, 0),
        ("auto", 5, 0, 0),
        ("auto", 5, 0, 0),
    ]


def test_put_and_reset_recipe_step_mode(data_dir: Path) -> None:
    add_recipe_profile(data_dir)
    client = _client()

    response = _put(client, f"{_PREFIX}/dating/profile_1/llm_step", {"mode": "manual"})

    assert response.status_code == 200
    body = response.json()
    assert body["profile_id"] == "profile_1"
    assert body["step"] == "llm_step"
    assert body["mode"] == "manual"
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        stored = read_step_settings(
            connection,
            "dating/profile_1",
            "llm_step",
            _CONFIG,
            "llm",
        )
        assert stored.mode is StepMode.MANUAL
        upsert_state(
            connection,
            "dating/profile_1",
            "llm_step",
            StepState(3, 6, _NOW, None, None, _NOW, "стоп"),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()

    reset_response = _post(client, f"{_PREFIX}/dating/profile_1/llm_step/reset")

    assert reset_response.status_code == 200
    reset_body = reset_response.json()
    assert reset_body["step"] == "llm_step"
    assert reset_body["mode"] == "auto"
    assert reset_body["error_streak"] == 0
    assert reset_body["idle_ticks"] == 0
    assert reset_body["trip_reason"] is None
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert get_state(connection, "dating/profile_1", "llm_step") == EMPTY_STATE
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("put", f"{_PREFIX}/dating/profile_1/generation", {"mode": "auto"}),
        ("put", f"{_PREFIX}/dating/profile_1/unknown", {"mode": "auto"}),
        ("post", f"{_PREFIX}/dating/profile_1/generation/reset", None),
        ("post", f"{_PREFIX}/dating/profile_1/unknown/reset", None),
        ("put", f"{_PREFIX}/dating/profile_1/bad.id", {"mode": "auto"}),
        ("post", f"{_PREFIX}/dating/profile_1/bad.id/reset", None),
        ("put", f"{_PREFIX}/dating/missing/llm_step", {"mode": "auto"}),
        ("post", f"{_PREFIX}/dating/missing/llm_step/reset", None),
    ],
)
def test_recipe_step_controls_reject_legacy_unknown_unsafe_and_missing(
    data_dir: Path,
    method: str,
    path: str,
    payload: dict[str, object] | None,
) -> None:
    add_recipe_profile(data_dir)

    response = _client().request(method, path, json=payload, headers=_headers())

    assert response.status_code == 422


@pytest.mark.parametrize("payload", [{"mode": "paused"}, {"mode": None}, {"unknown": 1}])
def test_put_recipe_step_rejects_an_invalid_body(
    data_dir: Path,
    payload: dict[str, object],
) -> None:
    add_recipe_profile(data_dir)

    response = _put(_client(), f"{_PREFIX}/dating/profile_1/llm_step", payload)

    assert response.status_code == 422


def test_run_recipe_step_starts_the_work_type_deployment(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(
        data_dir,
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {"id": "gen_step", "cube": "comfy"},
                    {"id": "llm_step", "cube": "llm"},
                    {"id": "local_step", "cube": "prompts"},
                ],
            }
        },
    )
    calls: list[tuple[str, dict[str, Any], int]] = []

    def fake_run(
        deployment: str,
        *,
        parameters: dict[str, Any],
        timeout: int,
    ) -> SimpleNamespace:
        calls.append((deployment, parameters, timeout))
        return SimpleNamespace(id=f"flow-run-{len(calls)}")

    monkeypatch.setattr(step_service, "run_deployment", fake_run)
    client = _client()

    expected = [
        ("gen_step", "generate_tick/generate_tick"),
        ("llm_step", "llm_tick/llm_tick"),
        ("local_step", "local_tick/local_tick"),
    ]
    for index, (step, deployment) in enumerate(expected, start=1):
        response = _post(client, f"{_PREFIX}/dating/profile_1/{step}/run")

        assert response.status_code == 202
        assert response.json() == {
            "profile_id": "profile_1",
            "step": step,
            "status": "started",
            "flow_run_id": f"flow-run-{index}",
        }
        assert calls[-1] == (
            deployment,
            {"scheduled_tick": False, "profile": "dating/profile_1", "step": step},
            0,
        )


def test_run_starter_failure_returns_503_json(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("prefect unavailable")

    monkeypatch.setattr(step_service, "run_deployment", failing)

    response = _post(_client(), f"{_PREFIX}/dating/profile_1/llm_step/run")

    assert response.status_code == 503
    assert response.json() == {"detail": "prefect unavailable"}


@pytest.mark.parametrize(
    "path",
    [
        f"{_PREFIX}/dating/profile_1/generation/run",
        f"{_PREFIX}/dating/profile_1/unknown/run",
        f"{_PREFIX}/dating/profile_1/bad.id/run",
        f"{_PREFIX}/dating/missing/llm_step/run",
    ],
)
def test_run_rejects_legacy_unknown_unsafe_and_missing(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    add_recipe_profile(data_dir)
    calls: list[object] = []
    monkeypatch.setattr(
        step_service,
        "run_deployment",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    response = _post(_client(), path)

    assert response.status_code == 422
    assert calls == []


def test_run_legacy_profile_returns_422(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(data_dir, "dating", "profile_1")
    calls: list[object] = []
    monkeypatch.setattr(
        step_service,
        "run_deployment",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    response = _post(_client(), f"{_PREFIX}/dating/profile_1/generation/run")

    assert response.status_code == 422
    assert calls == []


def test_repeated_runs_start_independent_runs_without_cancel(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    calls: list[tuple[str, dict[str, Any], int]] = []

    def fake_run(
        deployment: str,
        *,
        parameters: dict[str, Any],
        timeout: int,
    ) -> SimpleNamespace:
        calls.append((deployment, parameters, timeout))
        return SimpleNamespace(id=f"run-{len(calls)}")

    monkeypatch.setattr(step_service, "run_deployment", fake_run)
    client = _client()

    first = _post(client, f"{_PREFIX}/dating/profile_1/llm_step/run")
    second = _post(client, f"{_PREFIX}/dating/profile_1/llm_step/run")

    assert first.status_code == second.status_code == 202
    assert first.json()["flow_run_id"] == "run-1"
    assert second.json()["flow_run_id"] == "run-2"
    assert [call[2] for call in calls] == [0, 0]


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("get", _PREFIX, None),
        ("put", f"{_PREFIX}/dating/profile_1/llm_step", {"mode": "auto"}),
        ("post", f"{_PREFIX}/dating/profile_1/llm_step/reset", None),
        ("post", f"{_PREFIX}/dating/profile_1/llm_step/run", None),
    ],
)
def test_recipe_step_routes_require_the_token(
    data_dir: Path,
    method: str,
    path: str,
    payload: dict[str, object] | None,
) -> None:
    add_recipe_profile(data_dir)

    response = _client().request(method, path, json=payload, headers=_headers(None))

    assert response.status_code == 401


def test_run_route_is_denied_by_device_gate_without_cookie(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    monkeypatch.setenv("CONTENT_FACTORY_DEVICE_GATE_ENABLED", "true")
    get_settings.cache_clear()

    response = _post(_client(), f"{_PREFIX}/dating/profile_1/llm_step/run")

    assert response.status_code == 403
    assert response.json() == {"detail": "device not trusted"}


def test_step_routes_without_a_configured_token_return_503(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")
    add_recipe_profile(data_dir)

    assert _get(_client()).status_code == 503
    assert _post(_client(), f"{_PREFIX}/dating/profile_1/llm_step/run").status_code == 503


def test_run_endpoint_does_not_mutate_step_settings_or_state(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    settings = StepSettings(
        profile_id="dating/profile_1",
        step="llm_step",
        mode=StepMode.MANUAL,
        target=0,
        refill_at=0,
        limit=2,
        max_errors=3,
        max_idle_ticks=6,
    )
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_settings(connection, settings, _NOW)
        upsert_state(
            connection,
            "dating/profile_1",
            "llm_step",
            StepState(2, 4, _NOW, None, None, _NOW, "стоп"),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()
    monkeypatch.setattr(
        step_service,
        "run_deployment",
        lambda *_args, **_kwargs: SimpleNamespace(id="run-1"),
    )

    response = _post(_client(), f"{_PREFIX}/dating/profile_1/llm_step/run")

    assert response.status_code == 202
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert (
            read_step_settings(
                connection,
                "dating/profile_1",
                "llm_step",
                _CONFIG,
                "llm",
            )
            == settings
        )
        assert get_state(connection, "dating/profile_1", "llm_step") == StepState(
            2,
            4,
            _NOW,
            None,
            None,
            _NOW,
            "стоп",
        )
    finally:
        connection.close()


@pytest.mark.parametrize(
    "failure",
    [OperationalError("disk is full"), ConfigError("broken config")],
)
def test_run_endpoint_maps_storage_and_config_errors_to_500(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    add_recipe_profile(data_dir)

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise failure

    monkeypatch.setattr(steps_routes, "run_step", failing)

    response = _post(_client(), f"{_PREFIX}/dating/profile_1/llm_step/run")

    assert response.status_code == 500
    assert response.json() == {"detail": "step run failed"}
