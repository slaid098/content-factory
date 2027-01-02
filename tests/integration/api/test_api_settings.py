from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.unit.common.profile_helpers import add_profile
from tests.unit.common.settings_helpers import (
    DEFAULT_SETTINGS,
    config_path,
    settings_body,
    write_config,
)

from content_factory.api.app import create_app
from content_factory.exceptions import SettingsWriteError

_TOKEN = "settings-secret"
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}
_BACKUP_RE = re.compile(r"^config\.yaml\.bak-\d{8}-\d{6}(?:-\d+)?$")


@pytest.fixture
def data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the app at a temporary data directory and configure a token."""
    monkeypatch.delenv("CONTENT_FACTORY_DATA_DIR", raising=False)
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN", raising=False)
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_TOKEN", _TOKEN)
    return tmp_path


def _client() -> TestClient:
    return TestClient(create_app())


def _get(client: TestClient, path: str, *, token: str | None = _TOKEN) -> object:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return client.get(path, headers=headers)


def _post(
    client: TestClient,
    body: dict[str, object],
    *,
    token: str | None = _TOKEN,
) -> object:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return client.post("/api/v1/content/settings/preview", json=body, headers=headers)


def _put(
    client: TestClient,
    body: dict[str, object],
    *,
    token: str | None = _TOKEN,
) -> object:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return client.put("/api/v1/content/settings", json=body, headers=headers)


def test_settings_without_authorization_returns_401(data_dir: Path) -> None:
    client = _client()

    assert _get(client, "/api/v1/content/settings", token=None).status_code == 401
    assert _post(client, settings_body(), token=None).status_code == 401
    assert _put(client, settings_body(), token=None).status_code == 401


def test_settings_without_configured_token_returns_503(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")

    response = _get(_client(), "/api/v1/content/settings")

    assert response.status_code == 503
    assert _TOKEN not in response.text


def test_get_returns_safe_slice_and_seeds_template(data_dir: Path) -> None:
    response = _get(_client(), "/api/v1/content/settings")

    assert response.status_code == 200
    assert response.json() == DEFAULT_SETTINGS
    assert config_path(data_dir).is_file()
    assert _TOKEN not in response.text
    assert "DELIVERY_TOKEN" not in response.text
    assert "TELEGRAM" not in response.text


def test_get_keeps_duration_strings_from_file(data_dir: Path) -> None:
    write_config(
        data_dir,
        """
run:
  interval: "90m"
  max_duration: "45m"
languages:
  ru:
    enabled: false
    stock_target: 7
  en:
    enabled: true
    stock_target: 8
""",
    )

    response = _get(_client(), "/api/v1/content/settings")

    assert response.status_code == 200
    body = response.json()
    assert body["run"]["interval"] == "90m"
    assert body["run"]["max_duration"] == "45m"
    assert "languages" not in body
    assert "stock_target: 7" in config_path(data_dir).read_text(encoding="utf-8")


def test_get_broken_config_returns_500(data_dir: Path) -> None:
    write_config(data_dir, "run: [\n")

    response = _get(_client(), "/api/v1/content/settings")

    assert response.status_code == 500
    assert "YAML" in response.json()["detail"]


def test_preview_returns_diff_without_writing(data_dir: Path) -> None:
    response = _get(_client(), "/api/v1/content/settings")
    original = config_path(data_dir).read_text(encoding="utf-8")

    response = _post(_client(), settings_body(run={"batch": 25}))

    assert response.status_code == 200
    body = response.json()
    assert body["changed"] is True
    assert body["settings"]["run"]["batch"] == 25
    assert "--- config.yaml\n+++ config.yaml\n" in body["diff"]
    assert "-  batch: 20" in body["diff"]
    assert "+  batch: 25" in body["diff"]
    assert config_path(data_dir).read_text(encoding="utf-8") == original


def test_preview_without_changes_returns_empty_diff(data_dir: Path) -> None:
    response = _get(_client(), "/api/v1/content/settings")
    body = response.json()

    response = _post(_client(), body)

    assert response.status_code == 200
    assert response.json()["changed"] is False
    assert response.json()["diff"] == ""
    assert response.json()["settings"] == body


def test_preview_rejects_unknown_field(data_dir: Path) -> None:
    body = settings_body()
    body["unknown"] = True

    response = _post(_client(), body)

    assert response.status_code == 422
    assert not list(config_path(data_dir).parent.glob("config.yaml.bak-*"))


def test_apply_writes_backup_and_keeps_comments(data_dir: Path) -> None:
    _get(_client(), "/api/v1/content/settings")
    path = config_path(data_dir)
    original = path.read_text(encoding="utf-8")

    response = _put(
        _client(),
        settings_body(run={"batch": 25}, delivery={"max_count": 120}),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["changed"] is True
    assert _BACKUP_RE.fullmatch(body["backup"])
    assert path.with_name(body["backup"]).read_text(encoding="utf-8") == original
    updated = path.read_text(encoding="utf-8")
    assert "  batch: 25" in updated
    assert "  max_count: 120" in updated
    assert "# Максимальный объём производства за один тик, видео." in updated


def test_apply_without_changes_creates_no_backup(data_dir: Path) -> None:
    response = _get(_client(), "/api/v1/content/settings")
    body = response.json()
    path = config_path(data_dir)
    original = path.read_text(encoding="utf-8")

    response = _put(_client(), body)

    assert response.status_code == 200
    assert response.json()["changed"] is False
    assert response.json()["backup"] is None
    assert response.json()["diff"] == ""
    assert path.read_text(encoding="utf-8") == original
    assert list(path.parent.glob("config.yaml.bak-*")) == []


def test_apply_adds_missing_delivery(data_dir: Path) -> None:
    write_config(
        data_dir,
        """
run:
  batch: 20
  interval: "6h"
  max_duration: "45m"
  pause_between_languages: "5m"
search:
  max_queries: 30
  pause: "45s"
filter:
  max: 60
  pause: "20s"
download:
  workers: 2
  pause: "10s"
languages:
  ru:
    enabled: true
    stock_target: 150
  en:
    enabled: false
    stock_target: 100
""",
    )

    response = _put(_client(), settings_body())

    assert response.status_code == 200
    assert response.json()["changed"] is True
    assert "delivery:" in config_path(data_dir).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "body",
    [
        settings_body(run={"batch": 0}),
        settings_body(run={"batch": 1001}),
        settings_body(run={"batch": True}),
        settings_body(run={"batch": "20"}),
        settings_body(run={"interval": ""}),
        settings_body(run={"interval": "6 часов"}),
        settings_body(run={"max_duration": "0h"}),
        settings_body(search={"max_queries": 0}),
        settings_body(search={"max_queries": 501}),
        settings_body(filter={"max": 0}),
        settings_body(filter={"max": 10001}),
        settings_body(download={"workers": 0}),
        settings_body(download={"workers": 9}),
        settings_body(delivery={"max_count": 0}),
        settings_body(delivery={"max_count": 301}),
    ],
)
def test_apply_rejects_invalid_values(data_dir: Path, body: dict[str, object]) -> None:
    _get(_client(), "/api/v1/content/settings")
    path = config_path(data_dir)
    original = path.read_text(encoding="utf-8")

    response = _put(_client(), body)

    assert response.status_code == 422
    assert path.read_text(encoding="utf-8") == original
    assert list(path.parent.glob("config.yaml.bak-*")) == []


def test_apply_leaves_the_legacy_languages_block_untouched(data_dir: Path) -> None:
    path = write_config(
        data_dir,
        """
run:
  batch: 20
  interval: "15m"
  max_duration: "45m"
languages:
  ru:
    enabled: true
    stock_target: 150
  en:
    enabled: false
    stock_target: 100
""",
    )
    original = path.read_text(encoding="utf-8")

    response = _put(_client(), settings_body(run={"batch": 25}))

    assert response.status_code == 200
    updated = path.read_text(encoding="utf-8")
    assert "  batch: 25" in updated
    assert "  en:\n    enabled: false\n    stock_target: 100\n" in updated
    assert updated.count("languages:") == original.count("languages:") == 1


def test_apply_rejects_max_duration_below_pause(data_dir: Path) -> None:
    path = write_config(
        data_dir,
        """
run:
  max_duration: "3h"
  pause_between_languages: "2h"
languages:
  ru:
    enabled: true
    stock_target: 150
  en:
    enabled: false
    stock_target: 100
""",
    )
    original = path.read_text(encoding="utf-8")

    response = _put(_client(), settings_body())

    assert response.status_code == 422
    assert "pause_between_languages" in response.json()["detail"]
    assert path.read_text(encoding="utf-8") == original


def test_apply_broken_yaml_returns_422(data_dir: Path) -> None:
    path = write_config(data_dir, "run: [\n")

    response = _put(_client(), settings_body())

    assert response.status_code == 422
    assert "YAML" in response.json()["detail"]
    assert path.read_text(encoding="utf-8") == "run: [\n"


def test_apply_unknown_key_in_file_returns_422(data_dir: Path) -> None:
    path = write_config(data_dir, "unknown: 1\n")

    response = _put(_client(), settings_body())

    assert response.status_code == 422
    assert "unknown" in response.json()["detail"]
    assert path.read_text(encoding="utf-8") == "unknown: 1\n"


def test_apply_write_error_returns_500(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _get(_client(), "/api/v1/content/settings")
    path = config_path(data_dir)
    original = path.read_text(encoding="utf-8")

    def fail(*args: object, **kwargs: object) -> str:
        raise SettingsWriteError("boom")

    monkeypatch.setattr(
        "content_factory.services.settings.service.write_with_backup",
        fail,
    )

    response = _put(_client(), settings_body(run={"batch": 25}))

    assert response.status_code == 500
    assert response.json()["detail"] == "settings write failed"
    assert path.read_text(encoding="utf-8") == original


_GENERATOR_KEYS = {
    "max_servers",
    "items_per_server",
    "offer_refresh_seconds",
    "server_ready_timeout",
    "comfy_health_timeout",
    "comfy_health_interval",
    "cold_start_timeout",
    "video_timeout",
    "max_cost_per_hour",
    "max_inet_cost_per_gb",
    "inet_down",
    "image_gb",
    "video_gb",
    "avg_video_min",
    "safety_enabled",
    "safety_frames",
    "safety_threshold",
    "safety_nude_threshold",
    "safety_frame_attempts",
    "model",
}


def test_generator_settings_return_a_safe_read_only_dto(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GENERATOR_MAX_SERVERS", "5")
    monkeypatch.setenv("GENERATOR_ITEMS_PER_SERVER", "9")
    monkeypatch.setenv("GENERATOR_MAX_COST_PER_HOUR", "1.25")
    monkeypatch.setenv("GENERATOR_MODEL", "custom-model")
    monkeypatch.setenv("VAST_API_TOKEN", "vast-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-secret")

    response = _get(_client(), "/api/v1/content/settings/generator")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == _GENERATOR_KEYS
    assert body["max_servers"] == 5
    assert body["items_per_server"] == 9
    assert body["max_cost_per_hour"] == 1.25
    assert body["model"] == "custom-model"
    assert body["max_inet_cost_per_gb"] == 0.004
    assert body["inet_down"] == 500
    assert body["avg_video_min"] == 5.0
    assert body["safety_enabled"] is True
    assert body["safety_frames"] == 12
    assert body["safety_threshold"] == 0.5
    assert body["safety_nude_threshold"] == 0.3
    assert body["safety_frame_attempts"] == 2
    assert "vast-secret" not in response.text
    assert "openai-secret" not in response.text
    assert "vast_api_token" not in response.text
    assert "api_key" not in response.text


def test_generator_settings_return_the_new_server_defaults(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "GENERATOR_MAX_SERVERS",
        "GENERATOR_ITEMS_PER_SERVER",
        "GENERATOR_OFFER_REFRESH_SECONDS",
        "GENERATOR_SERVER_READY_TIMEOUT",
        "GENERATOR_COMFY_HEALTH_TIMEOUT",
        "GENERATOR_COMFY_HEALTH_INTERVAL",
        "GENERATOR_COLD_START_TIMEOUT",
        "GENERATOR_VIDEO_TIMEOUT",
        "GENERATOR_MAX_COST_PER_HOUR",
        "GENERATOR_MAX_INET_COST_PER_GB",
        "GENERATOR_INET_DOWN",
        "GENERATOR_IMAGE_GB",
        "GENERATOR_VIDEO_GB",
        "GENERATOR_AVG_VIDEO_MIN",
    ):
        monkeypatch.delenv(name, raising=False)

    body = _get(_client(), "/api/v1/content/settings/generator").json()

    assert body["max_servers"] == 1
    assert body["items_per_server"] == 50
    assert body["server_ready_timeout"] == 3600
    assert body["comfy_health_timeout"] == 300
    assert body["cold_start_timeout"] == 900
    assert body["video_timeout"] == 600
    assert body["max_inet_cost_per_gb"] == 0.004
    assert body["inet_down"] == 500
    assert body["image_gb"] == 8.0
    assert body["video_gb"] == 0.005


def test_generator_settings_require_token(data_dir: Path) -> None:
    response = _get(_client(), "/api/v1/content/settings/generator", token=None)

    assert response.status_code == 401


def test_generator_settings_without_configured_token_return_503(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CONTENT_FACTORY_DELIVERY_TOKEN")

    response = _get(_client(), "/api/v1/content/settings/generator")

    assert response.status_code == 503


def test_generator_settings_invalid_value_returns_500(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GENERATOR_MAX_SERVERS", "not-a-number")

    response = _get(_client(), "/api/v1/content/settings/generator")

    assert response.status_code == 500
    assert response.json() == {"detail": "generator settings unavailable"}
    assert "not-a-number" not in response.text


def _themes(client: TestClient) -> list[dict[str, object]]:
    response = client.get("/api/v1/content/settings/themes", headers=_HEADERS)
    assert response.status_code == 200
    return response.json()["themes"]


def _languages(client: TestClient) -> list[dict[str, object]]:
    response = client.get("/api/v1/content/settings/languages", headers=_HEADERS)
    assert response.status_code == 200
    return response.json()["languages"]


def test_theme_catalog_add_list_and_delete(data_dir: Path) -> None:
    client = _client()

    created = client.post(
        "/api/v1/content/settings/themes",
        json={"code": "psychology", "title": "Психология"},
        headers=_HEADERS,
    )

    assert created.status_code == 201
    assert created.json() == {"code": "psychology", "title": "Психология"}
    assert _themes(client) == [{"code": "psychology", "title": "Психология"}]

    duplicate = client.post(
        "/api/v1/content/settings/themes",
        json={"code": "psychology", "title": "Ещё раз"},
        headers=_HEADERS,
    )
    assert duplicate.status_code == 409
    assert "psychology" in duplicate.json()["detail"]

    deleted = client.delete("/api/v1/content/settings/themes/psychology", headers=_HEADERS)
    assert deleted.status_code == 204
    assert _themes(client) == []
    assert (
        client.delete("/api/v1/content/settings/themes/psychology", headers=_HEADERS).status_code
        == 404
    )


def test_theme_catalog_rejects_an_invalid_code(data_dir: Path) -> None:
    response = _client().post(
        "/api/v1/content/settings/themes",
        json={"code": "Bad Code", "title": "Плохая"},
        headers=_HEADERS,
    )

    assert response.status_code == 422


def test_theme_used_by_a_profile_cannot_be_deleted(data_dir: Path) -> None:
    client = _client()
    assert (
        client.post(
            "/api/v1/content/settings/themes",
            json={"code": "psychology", "title": "Психология"},
            headers=_HEADERS,
        ).status_code
        == 201
    )
    add_profile(data_dir, "dating", "profile_1", niche="psychology")

    response = client.delete("/api/v1/content/settings/themes/psychology", headers=_HEADERS)

    assert response.status_code == 409
    assert "psychology" in response.json()["detail"]
    assert _themes(client) == [{"code": "psychology", "title": "Психология"}]


def test_language_catalog_add_update_and_delete(data_dir: Path) -> None:
    client = _client()
    catalog = client.get("/api/v1/content/settings/languages/catalog", headers=_HEADERS)
    assert catalog.status_code == 200
    assert {"code": "ru", "title": "Русский"} in catalog.json()["languages"]

    created = client.post(
        "/api/v1/content/settings/languages",
        json={"code": "ru", "stock_target": 10},
        headers=_HEADERS,
    )
    assert created.status_code == 201
    assert created.json() == {"code": "ru", "title": "Русский", "stock_target": 10}

    duplicate = client.post(
        "/api/v1/content/settings/languages",
        json={"code": "ru", "stock_target": 20},
        headers=_HEADERS,
    )
    assert duplicate.status_code == 409

    updated = client.put(
        "/api/v1/content/settings/languages/ru",
        json={"stock_target": 25},
        headers=_HEADERS,
    )
    assert updated.status_code == 200
    assert _languages(client) == [{"code": "ru", "title": "Русский", "stock_target": 25}]

    assert (
        client.delete("/api/v1/content/settings/languages/ru", headers=_HEADERS).status_code == 204
    )
    assert _languages(client) == []
    assert (
        client.delete("/api/v1/content/settings/languages/ru", headers=_HEADERS).status_code == 404
    )


def test_language_catalog_rejects_unknown_or_invalid_values(data_dir: Path) -> None:
    client = _client()

    unknown = client.post(
        "/api/v1/content/settings/languages",
        json={"code": "zz", "stock_target": 10},
        headers=_HEADERS,
    )
    assert unknown.status_code == 422

    negative = client.post(
        "/api/v1/content/settings/languages",
        json={"code": "ru", "stock_target": -1},
        headers=_HEADERS,
    )
    assert negative.status_code == 422

    missing = client.put(
        "/api/v1/content/settings/languages/ru",
        json={"stock_target": 10},
        headers=_HEADERS,
    )
    assert missing.status_code == 404


def test_language_used_by_a_profile_cannot_be_deleted(data_dir: Path) -> None:
    client = _client()
    add_profile(data_dir, "dating", "profile_1", language="ru")

    response = client.delete("/api/v1/content/settings/languages/ru", headers=_HEADERS)

    assert response.status_code == 409
    assert "ru" in response.json()["detail"]
    assert _languages(client) == [{"code": "ru", "title": "Русский", "stock_target": 0}]
