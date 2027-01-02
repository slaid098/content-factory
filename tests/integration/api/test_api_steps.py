"""Production step API: listing, mode switching and guard reset."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.unit.common.profile_helpers import (
    add_profile,
    add_recipe_profile,
    set_profile_step,
)

from content_factory.api.app import create_app
from content_factory.config.settings import get_settings as config_settings
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db import production_items as item_queue
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError, OperationalError
from content_factory.db.steps import get_settings, get_state, upsert_settings, upsert_state
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.steps.settings import (
    EMPTY_STATE,
    StepMode,
    StepName,
    StepSettings,
    StepState,
)
from content_factory.services.device_trust import issue_link

steps_modes = import_module("content_factory.services.steps.modes")

_TOKEN = "delivery-secret"
_PREFIX = "/api/v1/production/steps"
_NOW = "2026-11-24T12:00:00+00:00"
_CONFIG = GeneratorConfig(target=20, refill_at=2)


def _add_uniq_recipe_profile(
    data_dir: Path,
    category: str = "uniq",
    name: str = "shorts_ru",
) -> Path:
    """Create a recipe-only uniqueization profile for step API tests."""
    return add_recipe_profile(
        data_dir,
        category,
        name,
        method="uniqueization",
        pipeline=["generation", "assembly"],
        recipe={
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [
                        {"id": "uniq", "cube": "uniq"},
                        {"id": "uniq_qc", "cube": "uniq_qc"},
                    ],
                }
            }
        },
    )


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


def _view(profile_id: str = "dating/profile_1", step: str = "vast") -> dict[str, Any]:
    return {
        "profile_id": profile_id,
        "step": step,
        "mode": "manual",
        "target": 0,
        "refill_at": 0,
        "limit": 1,
        "error_streak": 0,
        "idle_ticks": 0,
        "tripped_at": None,
        "trip_reason": None,
        "last_success_at": None,
    }


def _recipe_view(profile_id: str) -> dict[str, Any]:
    """Return the default view of the local claim step of a profile."""
    return {
        **_view(profile_id),
        "mode": "auto",
        "limit": 5,
    }


def _queue_view(profile_id: str, step: str) -> dict[str, Any]:
    return {
        **_view(profile_id),
        "step": step,
        "mode": "auto",
        "limit": 5,
    }


def _goal_view(profile_id: str) -> dict[str, Any]:
    """Return the virtual generation goal view of one profile."""
    return {
        **_view(profile_id, "generation"),
        "target": 20,
        "refill_at": 2,
    }


def _set_uniq_step(
    data_dir: Path,
    profile_id: str = "dating/profile_1",
    *,
    mode: StepMode = StepMode.MANUAL,
    target: int = 3,
    refill_at: int = 1,
) -> None:
    """Persist the uniq settings row of one profile."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_settings(
            connection,
            StepSettings(
                profile_id=profile_id,
                step="uniq",
                mode=mode,
                target=target,
                refill_at=refill_at,
                limit=1,
                max_errors=3,
                max_idle_ticks=6,
            ),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()


def test_list_returns_every_profile_with_defaults(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    add_profile(data_dir, "auto", "profile_2")
    set_profile_step(data_dir, "dating/profile_1", step="vast", target=5, refill_at=1)

    response = _get(_client())

    assert response.status_code == 200
    assert response.json() == {
        "steps": [
            _recipe_view("profile_2"),
            _queue_view("profile_2", "clef"),
            _queue_view("profile_2", "mp4"),
            _goal_view("profile_2"),
            {
                **_view("profile_1"),
                "mode": "auto",
                "target": 5,
                "refill_at": 1,
            },
            _queue_view("profile_1", "clef"),
            _queue_view("profile_1", "mp4"),
            _goal_view("profile_1"),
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
    listed = {step["step"]: step for step in _get(_client()).json()["steps"]}
    assert listed["generation"]["mode"] == "manual"
    assert listed["generation"]["target"] == 5


def test_put_switches_only_the_selected_uniq_profile(data_dir: Path) -> None:
    _add_uniq_recipe_profile(data_dir, "uniq", "shorts_ru")
    _add_uniq_recipe_profile(data_dir, "uniq", "shorts_en")
    _set_uniq_step(data_dir, "uniq/shorts_en", mode=StepMode.MANUAL)

    response = _put(
        _client(),
        f"{_PREFIX}/uniq/shorts_ru/uniq",
        {"mode": "auto", "target": 3},
    )

    assert response.status_code == 200
    assert response.json()["step"] == "uniq"
    assert response.json()["mode"] == "auto"
    assert response.json()["target"] == 3
    selected = response.json()["profile_id"]
    uniq_steps = [item for item in _get(_client()).json()["steps"] if item["step"] == "uniq"]
    assert len(uniq_steps) == 2
    modes = {item["profile_id"]: item["mode"] for item in uniq_steps}
    assert modes[selected] == "auto"
    assert [mode for profile_id, mode in modes.items() if profile_id != selected] == ["manual"]


def test_put_uniq_auto_accepts_a_stored_target(data_dir: Path) -> None:
    _add_uniq_recipe_profile(data_dir, "uniq", "shorts_ru")
    _set_uniq_step(data_dir, "uniq/shorts_ru", mode=StepMode.MANUAL, target=4)

    response = _put(
        _client(),
        f"{_PREFIX}/uniq/shorts_ru/uniq",
        {"mode": "auto"},
    )

    assert response.status_code == 200
    assert response.json()["mode"] == "auto"
    assert response.json()["target"] == 4


def test_put_uniq_target_keeps_the_other_stored_fields(data_dir: Path) -> None:
    _add_uniq_recipe_profile(data_dir, "uniq", "shorts_ru")
    _set_uniq_step(data_dir, "uniq/shorts_ru", mode=StepMode.MANUAL, target=1, refill_at=1)

    response = _put(
        _client(),
        f"{_PREFIX}/uniq/shorts_ru/uniq",
        {"mode": "manual", "target": 7},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "manual"
    assert body["target"] == 7
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        stored = get_settings(connection, "uniq/shorts_ru", "uniq", _CONFIG)
    finally:
        connection.close()
    assert stored.target == 7
    assert stored.refill_at == 1
    assert stored.limit == 1
    assert stored.max_errors == 3
    assert stored.max_idle_ticks == 6


@pytest.mark.parametrize("target", [-1])
def test_put_rejects_a_negative_target(data_dir: Path, target: int) -> None:
    _add_uniq_recipe_profile(data_dir, "uniq", "shorts_ru")

    response = _put(
        _client(),
        f"{_PREFIX}/uniq/shorts_ru/uniq",
        {"mode": "manual", "target": target},
    )

    assert response.status_code == 422


def test_put_profile_mode_switches_every_pipeline_step(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    set_profile_step(
        data_dir,
        "dating/profile_1",
        step="vast",
        mode=StepMode.MANUAL,
        target=5,
        refill_at=1,
    )

    response = _put(
        _client(),
        "/api/v1/production/profiles/dating/profile_1/mode",
        {"mode": "auto"},
    )

    assert response.status_code == 200
    steps = response.json()["steps"]
    assert [item["step"] for item in steps] == ["vast", "clef", "mp4", "generation"]
    assert all(item["mode"] == "auto" for item in steps)
    assert steps[0]["target"] == 5
    modes = {
        (item["profile_id"], item["step"]): item["mode"] for item in _get(_client()).json()["steps"]
    }
    assert modes["profile_1", "vast"] == "auto"
    assert modes["profile_1", "clef"] == "auto"
    assert modes["profile_1", "mp4"] == "auto"
    assert modes["profile_1", "generation"] == "auto"


def test_put_profile_mode_auto_switches_uniq_recipe_steps(data_dir: Path) -> None:
    _add_uniq_recipe_profile(data_dir, "uniq", "shorts_ru")
    _set_uniq_step(data_dir, "uniq/shorts_ru", mode=StepMode.MANUAL)

    response = _put(
        _client(),
        "/api/v1/production/profiles/uniq/shorts_ru/mode",
        {"mode": "auto"},
    )

    assert response.status_code == 200
    steps = response.json()["steps"]
    assert [item["step"] for item in steps] == ["uniq", "uniq_qc", "generation"]
    assert all(item["mode"] == "auto" for item in steps)


def test_put_profile_mode_keeps_a_step_outside_the_pipeline(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    _set_uniq_step(data_dir, "dating/profile_1", mode=StepMode.AUTO)

    response = _put(
        _client(),
        "/api/v1/production/profiles/dating/profile_1/mode",
        {"mode": "manual"},
    )

    assert response.status_code == 200
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert get_settings(connection, "dating/profile_1", "uniq", _CONFIG).mode is StepMode.AUTO
    finally:
        connection.close()


def test_put_profile_mode_rolls_back_when_a_later_write_fails(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_profile(data_dir, "dating", "profile_1")
    original = steps_modes.upsert_settings
    written: list[str] = []

    def failing(connection: Any, settings: Any, moment: str) -> None:
        written.append(settings.step)
        if len(written) == 2:
            raise OperationalError("disk is full")
        original(connection, settings, moment)

    monkeypatch.setattr(steps_modes, "upsert_settings", failing)

    response = _put(
        _client(),
        "/api/v1/production/profiles/dating/profile_1/mode",
        {"mode": "auto"},
    )

    assert response.status_code == 500
    assert written == ["vast", "clef"]
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert (
            get_settings(connection, "dating/profile_1", "vast", _CONFIG, "generate").mode
            is StepMode.MANUAL
        )
        assert (
            get_settings(connection, "dating/profile_1", "clef", _CONFIG, "llm").mode
            is StepMode.AUTO
        )
    finally:
        connection.close()


def test_profile_reset_clears_every_pipeline_step(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    set_profile_step(data_dir, "dating/profile_1", mode=StepMode.MANUAL)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        for step in ("vast", "clef", "mp4", StepName.GENERATION):
            upsert_state(
                connection,
                "dating/profile_1",
                step,
                StepState(3, 6, _NOW, None, None, _NOW, "стоп"),
                _NOW,
            )
        connection.commit()
    finally:
        connection.close()

    response = _post(_client(), "/api/v1/production/profiles/dating/profile_1/reset")

    assert response.status_code == 200
    steps = response.json()["steps"]
    assert [item["step"] for item in steps] == ["vast", "clef", "mp4", "generation"]
    assert all(item["mode"] == "auto" for item in steps)
    assert all(item["trip_reason"] is None for item in steps)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        for step in ("vast", "clef", "mp4", StepName.GENERATION):
            assert get_state(connection, "dating/profile_1", step) == EMPTY_STATE
    finally:
        connection.close()


def test_profile_reset_returns_uniq_recipe_steps_to_auto_and_clears_qc(
    data_dir: Path,
) -> None:
    _add_uniq_recipe_profile(data_dir, "uniq", "shorts_ru")
    _set_uniq_step(data_dir, "uniq/shorts_ru", mode=StepMode.AUTO)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_state(
            connection,
            "uniq/shorts_ru",
            "uniq_qc",
            StepState(3, 6, _NOW, None, None, _NOW, "QC упал"),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()

    response = _post(_client(), "/api/v1/production/profiles/uniq/shorts_ru/reset")

    assert response.status_code == 200
    steps = {item["step"]: item for item in response.json()["steps"]}
    assert set(steps) == {"uniq", "uniq_qc", "generation"}
    assert steps["uniq"]["mode"] == "auto"
    assert steps["uniq_qc"]["mode"] == "auto"
    assert steps["generation"]["mode"] == "auto"
    assert steps["uniq_qc"]["trip_reason"] is None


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


def test_reset_uniq_recipe_step_returns_auto_and_clears_the_guard(data_dir: Path) -> None:
    _add_uniq_recipe_profile(data_dir, "uniq", "shorts_ru")
    _set_uniq_step(data_dir, "uniq/shorts_ru", mode=StepMode.MANUAL)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_state(
            connection,
            "uniq/shorts_ru",
            "uniq",
            StepState(3, 6, _NOW, None, None, _NOW, "стоп"),
            _NOW,
        )
        connection.commit()
    finally:
        connection.close()

    response = _post(_client(), f"{_PREFIX}/uniq/shorts_ru/uniq/reset")

    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "auto"
    assert body["step"] == "uniq"
    assert body["error_streak"] == 0
    assert body["idle_ticks"] == 0
    assert body["tripped_at"] is None
    assert body["trip_reason"] is None
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert get_state(connection, "uniq/shorts_ru", "uniq") == EMPTY_STATE
    finally:
        connection.close()


def test_reset_missing_profile_returns_422(data_dir: Path) -> None:
    response = _post(_client(), f"{_PREFIX}/dating/missing/generation/reset")

    assert response.status_code == 422
    assert response.json() == {"detail": "profile not found"}


def test_flat_profile_id_mode_and_reset_routes(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    client = _client()

    switched = _put(client, "/api/v1/production/profiles/profile_1/mode", {"mode": "auto"})
    assert switched.status_code == 200
    assert [item["step"] for item in switched.json()["steps"]] == [
        "vast",
        "clef",
        "mp4",
        "generation",
    ]
    assert all(item["mode"] == "auto" for item in switched.json()["steps"])

    reset = _post(client, "/api/v1/production/profiles/profile_1/reset")
    assert reset.status_code == 200
    assert all(item["mode"] == "auto" for item in reset.json()["steps"])


def test_flat_profile_id_routes_map_unsafe_and_missing_ids(data_dir: Path) -> None:
    client = _client()

    unsafe = _put(
        client,
        "/api/v1/production/profiles/dating%5Cescape/mode",
        {"mode": "auto"},
    )
    assert unsafe.status_code == 422
    assert unsafe.json() == {"detail": "unsafe profile id"}

    missing = _put(client, "/api/v1/production/profiles/profile_999/mode", {"mode": "auto"})
    assert missing.status_code == 422
    assert missing.json() == {"detail": "profile not found"}

    reset = _post(client, "/api/v1/production/profiles/profile_999/reset")
    assert reset.status_code == 422
    assert reset.json() == {"detail": "profile not found"}


def test_flat_step_id_routes_switch_and_reset_one_step(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    client = _client()

    switched = _put(client, f"{_PREFIX}/profile_1/vast", {"mode": "manual", "target": 4})
    assert switched.status_code == 200
    body = switched.json()
    assert body["profile_id"] == "profile_1"
    assert body["step"] == "vast"
    assert body["mode"] == "manual"
    assert body["target"] == 4

    reset = _post(client, f"{_PREFIX}/profile_1/vast/reset")
    assert reset.status_code == 200
    assert reset.json()["mode"] == "auto"
    assert reset.json()["target"] == 4


def test_flat_step_id_routes_reject_broken_step_or_missing_profile(data_dir: Path) -> None:
    add_profile(data_dir, "dating", "profile_1")
    client = _client()

    broken_step = _put(client, f"{_PREFIX}/profile_1/bad%20step", {"mode": "auto"})
    assert broken_step.status_code == 422

    missing = _put(client, f"{_PREFIX}/profile_999/vast", {"mode": "auto"})
    assert missing.status_code == 422
    assert missing.json() == {"detail": "profile not found"}

    unknown = _put(client, f"{_PREFIX}/profile_1/rendering", {"mode": "auto"})
    assert unknown.status_code == 422


def test_invalid_runtime_config_maps_to_500(data_dir: Path) -> None:
    config_path = data_dir / CONFIG_DIR / CONFIG_FILENAME
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("generator: [", encoding="utf-8")

    response = _get(_client())

    assert response.status_code == 500
    assert response.json() == {"detail": "steps unavailable"}


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("get", _PREFIX, None),
        ("put", f"{_PREFIX}/dating/profile_1/generation", {"mode": "auto"}),
        ("post", f"{_PREFIX}/dating/profile_1/generation/reset", None),
        ("put", "/api/v1/production/profiles/dating/profile_1/mode", {"mode": "auto"}),
        ("post", "/api/v1/production/profiles/dating/profile_1/reset", None),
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
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")
    add_profile(data_dir, "dating", "profile_1")

    assert _get(_client()).status_code == 503


_QUEUE_PREFIX = "/api/v1/production/profiles"
_T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def _queue_url(category: str, name: str, suffix: str) -> str:
    return f"{_QUEUE_PREFIX}/{category}/{name}/{suffix}"


def _seed_queue_items(data_dir: Path) -> None:
    """Seed two queue rows and their journal transitions."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert item_queue.enqueue(
            connection,
            profile_id="dating/profile_1",
            variant_id="main",
            item_key="first",
            step_id="llm_step",
            inputs={"source": "first"},
            now=_T0,
        )
        assert item_queue.enqueue(
            connection,
            profile_id="dating/profile_1",
            variant_id="main",
            item_key="second",
            step_id="llm_step",
            inputs={"source": "second"},
            now=_T0 + timedelta(seconds=5),
        )
        connection.commit()
        claimed = item_queue.claim(
            connection,
            profile_id="dating/profile_1",
            owner="worker-1",
            now=_T0 + timedelta(seconds=10),
            limit=2,
        )
        assert len(claimed) == 2
        connection.commit()
        assert item_queue.mark_ok(
            connection,
            profile_id="dating/profile_1",
            variant_id="main",
            item_key="first",
            step_id="llm_step",
            owner="worker-1",
            now=_T0 + timedelta(seconds=15),
            outputs={"clip": {"path": "001.mp4", "meta": {"tags": ["готово"]}}, "score": 0.9},
        )
        assert item_queue.mark_rejected(
            connection,
            profile_id="dating/profile_1",
            variant_id="main",
            item_key="second",
            step_id="llm_step",
            owner="worker-1",
            now=_T0 + timedelta(seconds=20),
            reason="Плохой кадр: проверка не прошла",
        )
        connection.commit()
    finally:
        connection.close()


def _queue_counts(data_dir: Path) -> tuple[int, int, int]:
    """Count queue, journal and step-settings rows to prove read-only GETs."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        items = connection.execute("SELECT COUNT(*) FROM production_items").fetchone()[0]
        journal = connection.execute("SELECT COUNT(*) FROM production_item_journal").fetchone()[0]
        settings = connection.execute("SELECT COUNT(*) FROM step_settings").fetchone()[0]
        return int(items), int(journal), int(settings)
    finally:
        connection.close()


def test_items_return_newest_rows_with_statuses_reasons_outputs_and_limit(
    data_dir: Path,
) -> None:
    add_recipe_profile(data_dir)
    _seed_queue_items(data_dir)
    client = _client()
    before = _queue_counts(data_dir)

    response = client.get(_queue_url("dating", "profile_1", "items"), headers=_headers())

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["profile_id"] == "profile_1"
    rejected, done = body["items"]
    assert [item["item_key"] for item in body["items"]] == ["second", "first"]
    assert rejected["status"] == "rejected"
    assert rejected["reason"] == "Плохой кадр: проверка не прошла"
    assert rejected["step_id"] == "llm_step"
    assert rejected["variant_id"] == "main"
    assert rejected["created_at"] == "2026-12-01T10:00:05+00:00"
    assert rejected["updated_at"] >= rejected["created_at"]
    assert done["status"] == "done"
    assert done["outputs"] == {
        "clip": {"path": "001.mp4", "meta": {"tags": ["готово"]}},
        "score": 0.9,
    }
    assert done["reason"] is None
    limited = client.get(
        f"{_queue_url('dating', 'profile_1', 'items')}?limit=1",
        headers=_headers(),
    )
    assert limited.status_code == 200
    assert [item["item_key"] for item in limited.json()["items"]] == ["second"]
    assert _queue_counts(data_dir) == before


def test_items_and_journal_strip_prompt_and_media_outputs(data_dir: Path) -> None:
    add_recipe_profile(data_dir)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        assert item_queue.enqueue(
            connection,
            profile_id="dating/profile_1",
            variant_id="main",
            item_key="secret",
            step_id="llm_step",
            inputs={"prompt": "ВХОДНОЙ ПРОМПТ"},
            now=_T0,
        )
        connection.commit()
        assert item_queue.claim(
            connection,
            profile_id="dating/profile_1",
            owner="worker-1",
            now=_T0 + timedelta(seconds=1),
            limit=1,
        )
        connection.commit()
        assert item_queue.mark_ok(
            connection,
            profile_id="dating/profile_1",
            variant_id="main",
            item_key="secret",
            step_id="llm_step",
            owner="worker-1",
            now=_T0 + timedelta(seconds=2),
            outputs={
                "prompt": "СГЕНЕРИРОВАННЫЙ ПРОМПТ",
                "text": "ТЕКСТ ОТВЕТА МОДЕЛИ",
                "media": "/tmp/image.png",
                "base64": "AAAA",
                "model": "judge-model",
                "score": 0.9,
                "clip": {
                    "path": "001.mp4",
                    "meta": {"tags": ["готово"], "prompt": "ВЛОЖЕННЫЙ ПРОМПТ"},
                },
                "nested": {"prompt": "ЕЩЁ ПРОМПТ", "count": 2},
            },
        )
        connection.commit()
    finally:
        connection.close()
    client = _client()

    items = client.get(_queue_url("dating", "profile_1", "items"), headers=_headers())
    journal = client.get(_queue_url("dating", "profile_1", "journal"), headers=_headers())

    assert items.status_code == 200
    item = items.json()["items"][0]
    assert "inputs" not in item
    assert "state" not in item
    assert item["outputs"] == {
        "model": "judge-model",
        "score": 0.9,
        "clip": {"path": "001.mp4", "meta": {"tags": ["готово"]}},
        "nested": {"count": 2},
    }
    assert journal.status_code == 200
    entries = journal.json()["entries"]
    assert entries
    assert all("data" not in entry for entry in entries)
    dumped = json.dumps({"items": items.json(), "journal": journal.json()}, ensure_ascii=False)
    for secret in (
        "ВХОДНОЙ ПРОМПТ",
        "СГЕНЕРИРОВАННЫЙ ПРОМПТ",
        "ТЕКСТ ОТВЕТА МОДЕЛИ",
        "/tmp/image.png",
        "AAAA",
        "ВЛОЖЕННЫЙ ПРОМПТ",
        "ЕЩЁ ПРОМПТ",
    ):
        assert secret not in dumped


def test_journal_returns_newest_events_with_limit_and_unicode_reasons(data_dir: Path) -> None:
    add_recipe_profile(data_dir)
    _seed_queue_items(data_dir)
    client = _client()
    before = _queue_counts(data_dir)

    response = client.get(_queue_url("dating", "profile_1", "journal"), headers=_headers())

    assert response.status_code == 200
    body = response.json()
    assert body["profile_id"] == "profile_1"
    entries = body["entries"]
    created = [entry["created_at"] for entry in entries]
    assert created == sorted(created, reverse=True)
    assert entries[0]["event"] == "rejected"
    assert entries[0]["reason"] == "Плохой кадр: проверка не прошла"
    assert entries[0]["step_id"] == "llm_step"
    assert entries[0]["variant_id"] == "main"
    assert entries[0]["item_key"] == "second"
    assert entries[0]["event_id"]
    assert {"rejected", "ok", "started", "enqueued"} <= {entry["event"] for entry in entries}
    limited = client.get(
        f"{_queue_url('dating', 'profile_1', 'journal')}?limit=2",
        headers=_headers(),
    )
    assert limited.status_code == 200
    assert len(limited.json()["entries"]) == 2
    assert [entry["created_at"] for entry in limited.json()["entries"]] == created[:2]
    assert _queue_counts(data_dir) == before


def test_items_and_journal_are_empty_without_rows(data_dir: Path) -> None:
    add_recipe_profile(data_dir)
    client = _client()

    items = client.get(_queue_url("dating", "profile_1", "items"), headers=_headers())
    journal = client.get(_queue_url("dating", "profile_1", "journal"), headers=_headers())

    assert items.status_code == 200
    assert items.json() == {"profile_id": "profile_1", "items": []}
    assert journal.status_code == 200
    assert journal.json() == {"profile_id": "profile_1", "entries": []}


@pytest.mark.parametrize(
    ("suffix", "limit"),
    [("items", 0), ("items", 201), ("journal", 0), ("journal", 501)],
)
def test_items_and_journal_reject_out_of_range_limits(
    data_dir: Path,
    suffix: str,
    limit: int,
) -> None:
    add_recipe_profile(data_dir)

    response = _client().get(
        f"{_queue_url('dating', 'profile_1', suffix)}?limit={limit}",
        headers=_headers(),
    )

    assert response.status_code == 422


@pytest.mark.parametrize("suffix", ["items", "journal"])
def test_items_and_journal_reject_unsafe_missing_and_broken_profiles(
    data_dir: Path,
    suffix: str,
) -> None:
    add_recipe_profile(data_dir)
    broken = add_recipe_profile(data_dir, name="profile_2")
    (broken / "profile.yaml").write_text(
        "profile_type: shorts\nmethod: generation\npipeline: [generation]\n"
        "language: ru\nniche: dating\nrecipe:\n  variants: broken\n",
        encoding="utf-8",
    )
    client = _client()

    unsafe = client.get(
        f"{_QUEUE_PREFIX}/dating%5Cescape/profile_1/{suffix}",
        headers=_headers(),
    )
    assert unsafe.status_code == 422
    assert unsafe.json() == {"detail": "unsafe profile id"}

    missing = client.get(_queue_url("dating", "missing", suffix), headers=_headers())
    assert missing.status_code == 422
    assert missing.json() == {"detail": "profile not found"}

    broken_response = client.get(_queue_url("dating", "profile_2", suffix), headers=_headers())
    assert broken_response.status_code == 422
    assert broken_response.json() == {"detail": "profile not found"}
    assert str(data_dir) not in broken_response.text


@pytest.mark.parametrize("suffix", ["items", "journal"])
def test_items_and_journal_require_token(data_dir: Path, suffix: str) -> None:
    add_recipe_profile(data_dir)
    client = _client()
    path = _queue_url("dating", "profile_1", suffix)

    missing = client.get(path)
    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"
    wrong = client.get(path, headers=_headers("wrong"))
    assert wrong.status_code == 401


@pytest.mark.parametrize("suffix", ["items", "journal"])
def test_items_and_journal_return_503_without_configured_token(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
) -> None:
    add_recipe_profile(data_dir)
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")
    config_settings.cache_clear()

    response = _client().get(
        _queue_url("dating", "profile_1", suffix),
        headers=_headers("any"),
    )

    assert response.status_code == 503
    assert response.json() == {"detail": "delivery is disabled"}


@pytest.mark.parametrize("suffix", ["items", "journal"])
def test_items_and_journal_are_denied_by_device_gate_without_cookie(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
) -> None:
    add_recipe_profile(data_dir)
    monkeypatch.setenv("CONTENT_FACTORY_DEVICE_GATE_ENABLED", "true")
    config_settings.cache_clear()

    response = _client().get(_queue_url("dating", "profile_1", suffix))

    assert response.status_code == 403
    assert response.json() == {"detail": "device not trusted"}


def test_items_and_journal_accept_trusted_device_cookie(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    monkeypatch.setenv("CONTENT_FACTORY_DEVICE_GATE_ENABLED", "true")
    monkeypatch.setenv("CONTENT_FACTORY_DEVICE_COOKIE_SECURE", "false")
    config_settings.cache_clear()
    client = _client()
    issued = issue_link(data_dir / DB_DIR / DB_FILENAME, "phone", 24, 180)
    joined = client.get(f"/join/{issued.token}", follow_redirects=False)
    assert joined.status_code == 303
    cookie = joined.cookies["device_token"]

    for suffix in ("items", "journal"):
        response = client.get(
            _queue_url("dating", "profile_1", suffix),
            cookies={"device_token": cookie},
        )
        assert response.status_code == 200


def test_items_and_journal_return_503_when_device_check_fails(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    monkeypatch.setenv("CONTENT_FACTORY_DEVICE_GATE_ENABLED", "true")
    config_settings.cache_clear()

    def fail(*_args: object, **_kwargs: object) -> None:
        raise DatabaseError("database is down")

    monkeypatch.setattr("content_factory.api.device_gate.authenticate", fail)
    client = _client()

    for suffix in ("items", "journal"):
        response = client.get(
            _queue_url("dating", "profile_1", suffix),
            cookies={"device_token": "some-token"},
        )
        assert response.status_code == 503
        assert response.json() == {"detail": "device check unavailable"}


@pytest.mark.parametrize(
    ("suffix", "detail"),
    [("items", "items unavailable"), ("journal", "journal unavailable")],
)
def test_items_and_journal_map_database_failure_to_500(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
    detail: str,
) -> None:
    add_recipe_profile(data_dir)
    items_service = import_module("content_factory.services.steps.items")

    def fail(_path: Path) -> None:
        raise OperationalError("disk I/O error")

    monkeypatch.setattr(items_service, "connect_readonly", fail)

    response = _client().get(_queue_url("dating", "profile_1", suffix), headers=_headers())

    assert response.status_code == 500
    assert response.json() == {"detail": detail}
