"""Supplier step API: manual run, mode, reset, auth and error mapping."""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.unit.common.supplier_helpers import add_supplier

from content_factory.api.app import create_app
from content_factory.config.settings import get_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.steps import get_settings as read_step_settings
from content_factory.db.steps import get_state, upsert_settings, upsert_state
from content_factory.exceptions.errors import ConfigError, ProfileStorageError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.steps.settings import (
    EMPTY_STATE,
    StepMode,
    StepSettings,
    StepState,
)
from content_factory.schemas.suppliers.registry import supplier_owner_id
from content_factory.services.suppliers import run_supplier_refill

steps_routes = import_module("content_factory.api.v1.routes.steps")

_TOKEN = "delivery-secret"
_PREFIX = "/api/v1/production/suppliers"
_CONFIG = GeneratorConfig(target=20, refill_at=2)
_NOW = "2026-11-24T12:00:00+00:00"
_OWNER = "supplier/feed"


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


def _recipes_variants() -> dict[str, object]:
    return {
        "main": {
            "type": "video",
            "steps": [
                {"id": "gen_step", "cube": "comfy", "inputs": {}, "config": {}},
                {"id": "llm_step", "cube": "llm", "inputs": {}, "config": {}},
                {"id": "local_step", "cube": "prompts", "inputs": {}, "config": {}},
                {
                    "id": "stash",
                    "cube": "stash",
                    "inputs": {},
                    "config": {"supplier_id": "feed", "type": "video"},
                },
            ],
        }
    }


def _add_recipe_supplier(data_dir: Path) -> None:
    add_supplier(data_dir, "feed", target=10, refill_at=2, variants=_recipes_variants())


def test_run_supplier_step_starts_work_type_deployment(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_recipe_supplier(data_dir)
    calls: list[tuple[str, dict[str, Any], int]] = []

    def fake_run(
        deployment: str,
        *,
        parameters: dict[str, Any],
        timeout: int,
    ) -> SimpleNamespace:
        calls.append((deployment, parameters, timeout))
        return SimpleNamespace(id=f"flow-run-{len(calls)}")

    monkeypatch.setattr(steps_routes, "start_tick_deployment", fake_run)
    client = _client()

    expected = [
        ("gen_step", "generate_tick/generate_tick"),
        ("llm_step", "llm_tick/llm_tick"),
        ("local_step", "local_tick/local_tick"),
    ]
    for index, (step, deployment) in enumerate(expected, start=1):
        response = _post(client, f"{_PREFIX}/feed/{step}/run")

        assert response.status_code == 202
        assert response.json() == {
            "profile_id": _OWNER,
            "step": step,
            "status": "started",
            "flow_run_id": f"flow-run-{index}",
        }
        assert calls[-1] == (
            deployment,
            {"scheduled_tick": False, "supplier": "feed", "step": step},
            0,
        )
    assert [call[2] for call in calls] == [0, 0, 0]


def test_session_step_uses_the_generic_supplier_routes(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_recipe_supplier(data_dir)
    calls: list[tuple[str, dict[str, Any], int]] = []

    def fake_run(
        deployment: str,
        *,
        parameters: dict[str, Any],
        timeout: int,
    ) -> SimpleNamespace:
        calls.append((deployment, parameters, timeout))
        return SimpleNamespace(id="session-run-1")

    monkeypatch.setattr(steps_routes, "start_tick_deployment", fake_run)
    client = _client()

    run = _post(client, f"{_PREFIX}/feed/session/run")

    assert run.status_code == 202
    assert run.json() == {
        "profile_id": _OWNER,
        "step": "session",
        "status": "started",
        "flow_run_id": "session-run-1",
    }
    assert calls == [
        (
            "supplier_session/supplier_session",
            {"scheduled_tick": False, "supplier": "feed"},
            0,
        )
    ]

    switched = _put(client, f"{_PREFIX}/feed/session/mode", {"mode": "auto"})
    assert switched.status_code == 200
    assert (switched.json()["step"], switched.json()["mode"]) == ("session", "auto")
    alias = _put(client, f"{_PREFIX}/feed/session", {"mode": "manual"})
    assert alias.status_code == 200
    assert alias.json()["mode"] == "manual"

    reset = _post(client, f"{_PREFIX}/feed/session/reset")
    assert reset.status_code == 200
    assert reset.json()["mode"] == "manual"


def test_run_supplier_step_does_not_mutate_settings_guard_or_profiles(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_recipe_supplier(data_dir)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_settings(
            connection,
            StepSettings(
                profile_id=_OWNER,
                step="llm_step",
                mode=StepMode.MANUAL,
                target=3,
                refill_at=1,
                limit=2,
                max_errors=3,
                max_idle_ticks=6,
            ),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()
    calls: list[object] = []
    monkeypatch.setattr(
        steps_routes,
        "start_tick_deployment",
        lambda *args, **kwargs: calls.append((args, kwargs)) or SimpleNamespace(id="run-1"),
    )

    response = _post(_client(), f"{_PREFIX}/feed/llm_step/run")

    assert response.status_code == 202
    assert calls
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        rows = connection.execute(
            'SELECT mode, target, refill_at, "limit" FROM step_settings WHERE profile_id = ?',
            (_OWNER,),
        ).fetchall()
        assert [tuple(row) for row in rows] == [("manual", 3, 1, 2)]
        state_rows = connection.execute("SELECT COUNT(*) FROM step_state").fetchone()
        assert state_rows is not None and state_rows[0] == 0
        profile_rows = connection.execute("SELECT COUNT(*) FROM profiles").fetchone()
        assert profile_rows is not None and profile_rows[0] == 0
    finally:
        connection.close()


def test_run_supplier_step_returns_422_for_unknown_missing_and_unsafe(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_recipe_supplier(data_dir)
    calls: list[object] = []
    monkeypatch.setattr(
        steps_routes,
        "start_tick_deployment",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    for path in (
        f"{_PREFIX}/feed/unknown/run",
        f"{_PREFIX}/feed/bad.id/run",
        f"{_PREFIX}/missing/llm_step/run",
        f"{_PREFIX}/Feed/llm_step/run",
        f"{_PREFIX}/feed%20x/llm_step/run",
    ):
        response = _post(_client(), path)
        assert response.status_code == 422
    assert calls == []


def test_run_supplier_step_starter_failure_returns_503(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_recipe_supplier(data_dir)

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("http://prefect.internal/api?token=secret")

    monkeypatch.setattr(steps_routes, "start_tick_deployment", failing)

    response = _post(_client(), f"{_PREFIX}/feed/llm_step/run")

    assert response.status_code == 503
    assert response.json() == {"detail": "step run unavailable"}


def test_run_supplier_step_config_failure_returns_500(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_recipe_supplier(data_dir)

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise ConfigError("broken config")

    monkeypatch.setattr(steps_routes, "load_runtime_config", failing)

    response = _post(_client(), f"{_PREFIX}/feed/llm_step/run")

    assert response.status_code == 500
    assert response.json() == {"detail": "steps unavailable"}


def test_put_supplier_step_mode_and_alias_preserve_refill_at(data_dir: Path) -> None:
    _add_recipe_supplier(data_dir)
    client = _client()

    first = _put(
        client,
        f"{_PREFIX}/feed/llm_step",
        {"mode": "manual", "target": 8, "refill_at": 3},
    )
    alias = _put(
        client,
        f"{_PREFIX}/feed/llm_step/mode",
        {"mode": "auto"},
    )

    assert first.status_code == 200
    first_body = first.json()
    assert (first_body["profile_id"], first_body["step"]) == (_OWNER, "llm_step")
    assert (first_body["mode"], first_body["target"], first_body["refill_at"]) == (
        "manual",
        8,
        3,
    )
    assert alias.status_code == 200
    alias_body = alias.json()
    assert (alias_body["mode"], alias_body["target"], alias_body["refill_at"]) == (
        "auto",
        8,
        3,
    )
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        stored = read_step_settings(connection, _OWNER, "llm_step", _CONFIG, "llm")
        assert (stored.mode, stored.target, stored.refill_at) == (StepMode.AUTO, 8, 3)
        profile_rows = connection.execute("SELECT COUNT(*) FROM profiles").fetchone()
        assert profile_rows is not None and profile_rows[0] == 0
    finally:
        connection.close()


@pytest.mark.parametrize(
    "payload",
    [
        {"mode": "paused"},
        {"mode": None},
        {"unknown": 1},
        {"mode": "auto", "refill_at": -1},
        {"mode": "auto", "target": -2},
    ],
)
def test_put_supplier_step_rejects_invalid_body(
    data_dir: Path,
    payload: dict[str, object],
) -> None:
    _add_recipe_supplier(data_dir)

    response = _put(_client(), f"{_PREFIX}/feed/llm_step", payload)

    assert response.status_code == 422


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("put", f"{_PREFIX}/feed/unknown", {"mode": "auto"}),
        ("put", f"{_PREFIX}/feed/bad.id", {"mode": "auto"}),
        ("put", f"{_PREFIX}/missing/llm_step", {"mode": "auto"}),
        ("put", f"{_PREFIX}/Feed/llm_step", {"mode": "auto"}),
        ("post", f"{_PREFIX}/feed/unknown/reset", None),
        ("post", f"{_PREFIX}/feed/bad.id/reset", None),
        ("post", f"{_PREFIX}/missing/llm_step/reset", None),
        ("post", f"{_PREFIX}/Feed/llm_step/reset", None),
    ],
)
def test_supplier_step_controls_reject_unknown_unsafe_and_missing(
    data_dir: Path,
    method: str,
    path: str,
    payload: dict[str, object] | None,
) -> None:
    _add_recipe_supplier(data_dir)

    response = _client().request(method, path, json=payload, headers=_headers())

    assert response.status_code == 422


def test_reset_supplier_step_clears_guard_and_restores_default(data_dir: Path) -> None:
    _add_recipe_supplier(data_dir)
    _put(_client(), f"{_PREFIX}/feed/llm_step", {"mode": "manual"})
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_state(
            connection,
            _OWNER,
            "llm_step",
            StepState(3, 6, _NOW, None, None, _NOW, "стоп"),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()

    response = _post(_client(), f"{_PREFIX}/feed/llm_step/reset")

    assert response.status_code == 200
    body = response.json()
    assert body["profile_id"] == _OWNER
    assert body["step"] == "llm_step"
    assert body["mode"] == "auto"
    assert (body["error_streak"], body["idle_ticks"], body["trip_reason"]) == (0, 0, None)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert get_state(connection, _OWNER, "llm_step") == EMPTY_STATE
    finally:
        connection.close()


def test_supplier_manual_step_pauses_refill_and_reset_resumes(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_supplier(data_dir, "feed", target=3, refill_at=1, variants=_recipes_variants())
    client = _client()
    path = f"{_PREFIX}/feed/llm_step"

    paused = _put(client, path, {"mode": "manual"})
    assert paused.status_code == 200
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert run_supplier_refill(connection, data_dir) == 0
        rows = connection.execute(
            "SELECT COUNT(*) FROM production_items WHERE profile_id = ?",
            (_OWNER,),
        ).fetchone()
    finally:
        connection.close()
    assert rows is not None and rows[0] == 0

    calls: list[object] = []
    monkeypatch.setattr(
        steps_routes,
        "start_tick_deployment",
        lambda *args, **kwargs: calls.append((args, kwargs)) or SimpleNamespace(id="run-1"),
    )
    run = _post(client, f"{_PREFIX}/feed/llm_step/run")
    assert run.status_code == 202
    assert calls

    reset = _post(client, f"{_PREFIX}/feed/llm_step/reset")

    assert reset.status_code == 200
    assert reset.json()["mode"] == "auto"
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        created = run_supplier_refill(connection, data_dir)
        keys = [
            row[0]
            for row in connection.execute(
                "SELECT item_key FROM production_items WHERE profile_id = ? ORDER BY item_key",
                (_OWNER,),
            ).fetchall()
        ]
    finally:
        connection.close()
    assert created == 3
    assert keys == ["refill-000001", "refill-000002", "refill-000003"]


def test_supplier_step_mode_storage_failure_returns_500(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_recipe_supplier(data_dir)

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise ProfileStorageError("db down")

    monkeypatch.setattr(steps_routes, "update_supplier_step_mode", failing)

    response = _put(_client(), f"{_PREFIX}/feed/llm_step", {"mode": "auto"})

    assert response.status_code == 500
    assert response.json() == {"detail": "step write failed"}


def test_supplier_step_reset_storage_failure_returns_500(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_recipe_supplier(data_dir)

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise ProfileStorageError("db down")

    monkeypatch.setattr(steps_routes, "reset_supplier_step", failing)

    response = _post(_client(), f"{_PREFIX}/feed/llm_step/reset")

    assert response.status_code == 500
    assert response.json() == {"detail": "step reset failed"}


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("put", f"{_PREFIX}/feed/llm_step", {"mode": "auto"}),
        ("put", f"{_PREFIX}/feed/llm_step/mode", {"mode": "auto"}),
        ("post", f"{_PREFIX}/feed/llm_step/reset", None),
        ("post", f"{_PREFIX}/feed/llm_step/run", None),
    ],
)
def test_supplier_step_routes_require_the_token(
    data_dir: Path,
    method: str,
    path: str,
    payload: dict[str, object] | None,
) -> None:
    _add_recipe_supplier(data_dir)

    response = _client().request(method, path, json=payload, headers=_headers(None))

    assert response.status_code == 401


def test_supplier_step_run_and_mode_are_denied_by_device_gate_without_cookie(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_recipe_supplier(data_dir)
    monkeypatch.setenv("CONTENT_FACTORY_DEVICE_GATE_ENABLED", "true")
    get_settings.cache_clear()

    run_response = _post(_client(), f"{_PREFIX}/feed/llm_step/run")
    put_response = _put(_client(), f"{_PREFIX}/feed/llm_step", {"mode": "auto"})

    assert run_response.status_code == 403
    assert run_response.json() == {"detail": "device not trusted"}
    assert put_response.status_code == 403


def test_supplier_step_routes_without_configured_token_return_503(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")
    get_settings.cache_clear()
    _add_recipe_supplier(data_dir)

    response = _post(_client(), f"{_PREFIX}/feed/llm_step/run")

    assert response.status_code == 503


def test_supplier_owner_id_is_used_in_run_descriptor(data_dir: Path) -> None:
    _add_recipe_supplier(data_dir)
    assert supplier_owner_id("feed") == _OWNER
