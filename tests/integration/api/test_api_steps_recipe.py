"""Recipe step controls and manual run endpoint."""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from tests.unit.common.profile_helpers import add_profile, add_recipe_profile

from content_factory.api.app import create_app
from content_factory.config.settings import get_settings
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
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
from content_factory.services.profiles import list_profiles, run_recipe_refill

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
        ("profile_1", "generation"),
    ]
    assert [(item["mode"], item["limit"], item["target"], item["refill_at"]) for item in steps] == [
        ("manual", 1, 0, 0),
        ("auto", 5, 0, 0),
        ("auto", 5, 0, 0),
        ("manual", 1, 20, 2),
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
        ("put", f"{_PREFIX}/dating/profile_1/unknown", {"mode": "auto"}),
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


def test_recipe_profile_virtual_generation_mode_and_refill_at(data_dir: Path) -> None:
    add_recipe_profile(data_dir)
    client = _client()

    response = _put(
        client,
        f"{_PREFIX}/dating/profile_1/generation",
        {"mode": "auto", "target": 12, "refill_at": 3},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["profile_id"] == "profile_1"
    assert body["step"] == "generation"
    assert body["mode"] == "auto"
    assert body["target"] == 12
    assert body["refill_at"] == 3
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        stored = read_step_settings(
            connection,
            "dating/profile_1",
            "generation",
            _CONFIG,
            "generate",
        )
        assert (stored.mode, stored.target, stored.refill_at) == (StepMode.AUTO, 12, 3)
    finally:
        connection.close()

    reset_response = _post(client, f"{_PREFIX}/dating/profile_1/generation/reset")

    assert reset_response.status_code == 200
    assert reset_response.json()["step"] == "generation"
    assert reset_response.json()["mode"] == "auto"
    assert reset_response.json()["error_streak"] == 0


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/production/profiles/profile_1/mode",
        "/api/v1/production/profiles/dating/profile_1/mode",
    ],
)
def test_profile_mode_pauses_recipe_steps_and_stops_refill(
    data_dir: Path,
    path: str,
) -> None:
    add_recipe_profile(data_dir)
    client = _client()
    start = _put(
        client,
        f"{_PREFIX}/dating/profile_1/generation",
        {"mode": "auto", "target": 3, "refill_at": 1},
    )
    assert start.status_code == 200

    response = _put(client, path, {"mode": "manual"})

    assert response.status_code == 200
    steps = response.json()["steps"]
    assert [item["step"] for item in steps] == ["llm_step", "local_step", "generation"]
    assert all(item["mode"] == "manual" for item in steps)
    assert (steps[-1]["target"], steps[-1]["refill_at"]) == (3, 1)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert run_recipe_refill(connection, data_dir, list_profiles(data_dir)) == 0
        rows = connection.execute(
            "SELECT COUNT(*) FROM production_items WHERE profile_id = ?",
            ("dating/profile_1",),
        ).fetchone()
    finally:
        connection.close()
    assert rows is not None and rows[0] == 0


def test_repeated_profile_manual_is_idempotent_and_manual_run_keeps_pause(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    client = _client()
    path = "/api/v1/production/profiles/profile_1/mode"

    first = _put(client, path, {"mode": "manual"})
    second = _put(client, path, {"mode": "manual"})

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json() == first.json()
    calls: list[object] = []
    monkeypatch.setattr(
        steps_routes,
        "start_tick_deployment",
        lambda *args, **kwargs: calls.append((args, kwargs)) or SimpleNamespace(id="run-1"),
    )

    response = _post(client, f"{_PREFIX}/dating/profile_1/llm_step/run")

    assert response.status_code == 202
    assert calls
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        stored = read_step_settings(connection, "dating/profile_1", "generation", _CONFIG)
    finally:
        connection.close()
    assert stored.mode is StepMode.MANUAL


def test_profile_reset_after_trip_returns_auto_and_refill_continues(data_dir: Path) -> None:
    add_recipe_profile(data_dir)
    client = _client()
    assert (
        _put(
            client,
            f"{_PREFIX}/dating/profile_1/generation",
            {"mode": "auto", "target": 2, "refill_at": 0},
        ).status_code
        == 200
    )
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert run_recipe_refill(connection, data_dir, list_profiles(data_dir)) == 2
        connection.execute(
            """
            UPDATE production_items SET status = 'rejected'
            WHERE profile_id = ? AND item_key = 'refill-video-000001'
            """,
            ("dating/profile_1",),
        )
        upsert_state(
            connection,
            "dating/profile_1",
            "generation",
            StepState(3, 6, _NOW, None, None, _NOW, "стоп"),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()
    paused = _put(client, "/api/v1/production/profiles/profile_1/mode", {"mode": "manual"})
    assert paused.status_code == 200
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert run_recipe_refill(connection, data_dir, list_profiles(data_dir)) == 0
    finally:
        connection.close()

    response = _post(client, "/api/v1/production/profiles/profile_1/reset")

    assert response.status_code == 200
    steps = {item["step"]: item for item in response.json()["steps"]}
    assert steps["generation"]["mode"] == "auto"
    assert steps["generation"]["trip_reason"] is None
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        created = run_recipe_refill(connection, data_dir, list_profiles(data_dir))
        keys = [
            row[0]
            for row in connection.execute(
                "SELECT item_key FROM production_items WHERE profile_id = ? ORDER BY item_key",
                ("dating/profile_1",),
            ).fetchall()
        ]
    finally:
        connection.close()
    assert created == 1
    assert keys == [
        "refill-video-000001",
        "refill-video-000002",
        "refill-video-000003",
    ]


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

    monkeypatch.setattr(steps_routes, "start_tick_deployment", fake_run)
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
        raise RuntimeError("http://prefect.internal/api?token=secret")

    monkeypatch.setattr(steps_routes, "start_tick_deployment", failing)

    response = _post(_client(), f"{_PREFIX}/dating/profile_1/llm_step/run")

    assert response.status_code == 503
    assert response.json() == {"detail": "step run unavailable"}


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
        steps_routes,
        "start_tick_deployment",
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
        steps_routes,
        "start_tick_deployment",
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

    monkeypatch.setattr(steps_routes, "start_tick_deployment", fake_run)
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
        steps_routes,
        "start_tick_deployment",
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


def test_run_with_broken_runtime_config_returns_500_without_starter(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    config = data_dir / CONFIG_DIR / CONFIG_FILENAME
    config.parent.mkdir(parents=True)
    config.write_text("generator: [\n", encoding="utf-8")
    calls: list[object] = []
    monkeypatch.setattr(
        steps_routes,
        "start_tick_deployment",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    response = _post(_client(), f"{_PREFIX}/dating/profile_1/llm_step/run")

    assert response.status_code == 500
    assert response.json() == {"detail": "steps unavailable"}
    assert calls == []


def test_long_recipe_step_id_does_not_break_list_or_profile_controls(data_dir: Path) -> None:
    add_recipe_profile(data_dir, name="profile_1")
    add_recipe_profile(data_dir, name="profile_2")
    long_id = "a" * 65
    bad_profile = {
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "assembly"],
        "language": "ru",
        "niche": "dating",
        "recipe": {
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [{"id": long_id, "cube": "llm"}],
                }
            }
        },
    }
    (data_dir / "profiles" / "dating" / "profile_2" / "profile.yaml").write_text(
        yaml.safe_dump(bad_profile, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    client = _client()

    list_response = _get(client)

    assert list_response.status_code == 200
    assert [(item["profile_id"], item["step"]) for item in list_response.json()["steps"]] == [
        ("profile_1", "llm_step"),
        ("profile_1", "local_step"),
        ("profile_1", "generation"),
    ]
    mode_response = _put(
        client,
        "/api/v1/production/profiles/dating/profile_2/mode",
        {"mode": "auto"},
    )
    reset_response = _post(
        client,
        "/api/v1/production/profiles/dating/profile_2/reset",
    )
    step_put = _put(client, f"{_PREFIX}/dating/profile_2/{long_id}", {"mode": "auto"})
    step_reset = _post(client, f"{_PREFIX}/dating/profile_2/{long_id}/reset")

    assert mode_response.status_code == 422
    assert reset_response.status_code == 422
    assert step_put.status_code == 422
    assert step_reset.status_code == 422


def test_recipe_step_with_legacy_name_is_listed_controlled_and_run(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(
        data_dir,
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {"id": "generation", "cube": "prompts"},
                    {"id": "text", "cube": "llm"},
                    {"id": "uniq", "cube": "prompts"},
                    {"id": "uniq_qc", "cube": "llm"},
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
        return SimpleNamespace(id=f"run-{len(calls)}")

    monkeypatch.setattr(steps_routes, "start_tick_deployment", fake_run)
    client = _client()

    list_response = _get(client)
    assert list_response.status_code == 200
    steps = list_response.json()["steps"]
    assert [item["step"] for item in steps] == ["generation", "text", "uniq", "uniq_qc"]
    assert [(item["mode"], item["limit"], item["target"]) for item in steps] == [
        ("auto", 5, 0),
        ("auto", 5, 0),
        ("auto", 5, 0),
        ("auto", 5, 0),
    ]

    put_response = _put(client, f"{_PREFIX}/dating/profile_1/uniq", {"mode": "auto"})
    assert put_response.status_code == 200
    assert put_response.json()["step"] == "uniq"
    assert put_response.json()["mode"] == "auto"

    run_generation = _post(client, f"{_PREFIX}/dating/profile_1/generation/run")
    run_uniq = _post(client, f"{_PREFIX}/dating/profile_1/uniq/run")

    assert run_generation.status_code == 202
    assert run_generation.json()["step"] == "generation"
    assert run_uniq.status_code == 202
    assert run_uniq.json()["step"] == "uniq"
    assert calls == [
        (
            "local_tick/local_tick",
            {"scheduled_tick": False, "profile": "dating/profile_1", "step": "generation"},
            0,
        ),
        (
            "local_tick/local_tick",
            {"scheduled_tick": False, "profile": "dating/profile_1", "step": "uniq"},
            0,
        ),
    ]

    reset_response = _post(client, f"{_PREFIX}/dating/profile_1/uniq_qc/reset")
    assert reset_response.status_code == 200
    assert reset_response.json()["step"] == "uniq_qc"
    assert reset_response.json()["mode"] == "auto"
