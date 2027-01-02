"""Read-only safe settings overview from config, env, DB and Prefect."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.unit.common.profile_helpers import (
    add_recipe_profile,
    seed_catalog,
    set_profile_step,
)

from content_factory.config.settings import get_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import OperationalError
from content_factory.db.profiles import update_language_target
from content_factory.exceptions.errors import ConfigError
from content_factory.schemas.steps.settings import StepMode
from content_factory.services.settings import overview


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "CONTENT_FACTORY_DATA_DIR",
        "CONTENT_FACTORY_DELIVERY_RETENTION_HOURS",
        "CONTENT_FACTORY_DEVICE_LINK_TTL_HOURS",
        "CONTENT_FACTORY_DEVICE_TTL_DAYS",
        "CONTENT_FACTORY_DEVICE_GATE_ENABLED",
        "CONTENT_FACTORY_DELIVERY_TOKEN",
        "CONTENT_FACTORY_DATABASE_URL",
        "CONTENT_FACTORY_PREFECT_CONFIG",
        "GENERATOR_RENT_POOL_SIZE",
        "GENERATOR_SAFETY_ENABLED",
        "GENERATOR_SAFETY_FRAMES",
        "GENERATOR_SAFETY_THRESHOLD",
        "GENERATOR_SAFETY_NUDE_THRESHOLD",
        "GENERATOR_SAFETY_FRAME_ATTEMPTS",
        "GENERATOR_COMFY_JOB_TIMEOUT",
        "GENERATOR_COMFY_HEALTH_TIMEOUT",
        "GENERATOR_MODEL",
        "GENERATOR_JUDGE_MODEL",
        "OPENAI_API_KEY",
        "VAST_API_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()


def test_defaults_are_safe_and_do_not_create_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONTENT_FACTORY_DEVICE_GATE_ENABLED", "true")
    get_settings.cache_clear()

    result = overview.read_only_settings(tmp_path)

    assert result.run["batch"] == 20
    assert result.run["interval"] == "15m"
    assert result.run["max_duration"] == "45m"
    assert result.session == {"queries": 3, "duration": "5m"}
    assert result.generator["target"] == 20
    assert result.generator["refill_at"] == 2
    assert result.languages["ru"] == {"enabled": True, "stock_target": 150}
    groups = {group.key: group for group in result.groups}
    production_rows = {row.key: row for row in groups["production"].rows}
    assert (
        production_rows["languages.ru.stock_target"].description == "Цель стока для русского языка"
    )
    assert result.delivery["max_count"] == 100
    assert result.delivery["retention_hours"] == 24
    assert result.delivery_retention_hours == 24
    assert result.device["gate_enabled"] is True
    assert result.device["link_ttl_hours"] == 24
    assert result.link_ttl_hours == 24
    assert result.link_ttl_seconds == 24 * 3600
    assert result.device["ttl_days"] == 180
    assert result.device_ttl_days == 180
    assert result.rent_pool_size == 1
    assert result.safety == {
        "enabled": True,
        "frames": 12,
        "threshold": 0.5,
        "nude_threshold": 0.3,
        "frame_attempts": 2,
        "job_timeout_seconds": 1800,
        "health_timeout_seconds": 300,
        "rent_pool_size": 1,
    }
    assert result.safety_frames == 12
    assert result.safety_threshold == 0.5
    assert result.safety_nude_threshold == 0.3
    assert result.safety_frame_attempts == 2
    assert result.comfy_job_timeout == 1800
    assert result.comfy_health_timeout == 300

    generation = result.steps["generation"]
    assert generation["mode"] == "manual"
    assert generation["target"] == 20
    assert generation["refill_at"] == 2
    assert generation["limit"] == 1
    for step in ("text", "assembly"):
        assert result.steps[step]["mode"] == "auto"
        assert result.steps[step]["limit"] == 5
    assert set(result.steps) == {"generation", "text", "assembly"}
    for settings in result.steps.values():
        assert settings["max_errors"] == 3
        assert settings["max_idle_ticks"] == 6
        assert settings["guard"] == {"max_errors": 3, "max_idle_ticks": 6}

    assert result.prefect["available"] is True
    assert result.schedules["titles"]["schedule"] == "*/10 * * * *"
    assert "titles" in result.prefect["by_tick"]["*/10 * * * *"]
    steps_guard = {row.key: row for row in groups["steps_guard"].rows}
    assert "uniq_qc" not in steps_guard
    prefect_rows = {row.key: row for row in groups["prefect"].rows}
    assert set(prefect_rows) == {
        "collect / filter / download / queries",
        "titles",
    }
    assert prefect_rows["collect / filter / download / queries"].value == "*/15 мин"
    assert prefect_rows["titles"].value == "*/10 мин"
    assert result.profile_steps == []
    assert list(tmp_path.iterdir()) == []


def test_environment_overrides_are_read_and_secrets_never_returned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_RETENTION_HOURS", "48")
    monkeypatch.setenv("CONTENT_FACTORY_DEVICE_LINK_TTL_HOURS", "12")
    monkeypatch.setenv("CONTENT_FACTORY_DEVICE_TTL_DAYS", "30")
    monkeypatch.setenv("CONTENT_FACTORY_DEVICE_GATE_ENABLED", "true")
    monkeypatch.setenv("GENERATOR_RENT_POOL_SIZE", "3")
    monkeypatch.setenv("GENERATOR_SAFETY_FRAMES", "8")
    monkeypatch.setenv("GENERATOR_SAFETY_THRESHOLD", "0.4")
    monkeypatch.setenv("GENERATOR_SAFETY_NUDE_THRESHOLD", "0.2")
    monkeypatch.setenv("GENERATOR_SAFETY_FRAME_ATTEMPTS", "1")
    monkeypatch.setenv("GENERATOR_COMFY_JOB_TIMEOUT", "1200")
    monkeypatch.setenv("GENERATOR_COMFY_HEALTH_TIMEOUT", "120")
    monkeypatch.setenv("GENERATOR_MODEL", "writer-model")
    monkeypatch.setenv("GENERATOR_JUDGE_MODEL", "judge-model")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-secret-value")
    monkeypatch.setenv("VAST_API_TOKEN", "vast-secret-value")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "telegram-secret-value")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456789")
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_TOKEN", "delivery-secret-value")
    monkeypatch.setenv(
        "CONTENT_FACTORY_DATABASE_URL",
        "postgresql://user:database-secret-value@127.0.0.1:1/content_factory",
    )
    monkeypatch.setattr(overview, "db_exists", lambda path: False)
    get_settings.cache_clear()

    result = overview.read_only_settings(tmp_path)
    payload = json.dumps(result.model_dump(mode="json"), ensure_ascii=False)

    assert result.delivery["retention_hours"] == 48
    assert result.device == {
        "gate_enabled": True,
        "link_ttl_hours": 12,
        "link_ttl_seconds": 12 * 3600,
        "ttl_days": 30,
        "cookie_secure": True,
    }
    assert result.generator["rent_pool_size"] == 3
    assert result.generator["model"] == "writer-model"
    assert result.generator["judge_model"] == "judge-model"
    assert result.safety["frames"] == 8
    assert result.safety["threshold"] == 0.4
    assert result.safety["nude_threshold"] == 0.2
    assert result.safety["frame_attempts"] == 1
    assert result.safety["job_timeout_seconds"] == 1200
    assert result.safety["health_timeout_seconds"] == 120
    assert result.env["CONTENT_FACTORY_DELIVERY_RETENTION_HOURS"] == 48
    assert result.env["GENERATOR_RENT_POOL_SIZE"] == 3
    assert result.env["GENERATOR_MODEL"] == "writer-model"

    for secret in (
        "openai-secret-value",
        "vast-secret-value",
        "telegram-secret-value",
        "123456789",
        "delivery-secret-value",
        "database-secret-value",
    ):
        assert secret not in payload
    for forbidden_key in (
        "VAST_API_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "CONTENT_FACTORY_DELIVERY_TOKEN",
        "CONTENT_FACTORY_DATABASE_URL",
    ):
        assert forbidden_key not in result.env
        assert forbidden_key not in payload
    groups = {group.key: group for group in result.groups}
    secrets_rows = {row.key: row.value for row in groups["secrets_llm"].rows}
    assert secrets_rows["OPENAI_API_KEY"] == "скрыт"
    assert secrets_rows["OPENAI_BASE_URL"] == "https://ollama.com/v1"


def test_database_languages_steps_and_canonical_profile_ids_are_exposed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    seed_catalog(
        tmp_path,
        themes=("dating",),
        languages=("de", "ru"),
        targets={"de": 42, "ru": 150},
    )
    add_recipe_profile(
        tmp_path,
        "dating",
        "profile_1",
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {"id": "generation", "cube": "claim"},
                    {"id": "text", "cube": "llm"},
                ],
            }
        },
        values={"language": "ru", "niche": "dating"},
    )
    set_profile_step(tmp_path, "dating/profile_1", mode=StepMode.AUTO, target=7, refill_at=1)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        update_language_target(connection, "ru", 77)
        connection.commit()
    finally:
        connection.close()

    result = overview.read_only_settings(tmp_path)

    assert result.languages["de"] == {
        "code": "de",
        "title": "Немецкий",
        "enabled": True,
        "stock_target": 42,
    }
    assert result.languages["ru"]["stock_target"] == 77
    profile_steps = {(view["profile_id"], view["step"]): view for view in result.profile_steps}
    assert profile_steps[("profile_1", "generation")]["target"] == 7
    assert profile_steps[("profile_1", "generation")]["refill_at"] == 1
    assert profile_steps[("profile_1", "generation")]["mode"] == "auto"
    assert profile_steps[("profile_1", "text")]["mode"] == "auto"
    assert profile_steps[("profile_1", "text")]["limit"] == 5
    assert all(profile_id == "profile_1" for profile_id, _step in profile_steps)


def test_missing_prefect_config_is_reported_as_unknown_not_fabricated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONTENT_FACTORY_PREFECT_CONFIG", str(tmp_path / "missing.yaml"))

    result = overview.read_only_settings(tmp_path)

    assert result.prefect["available"] is False
    assert result.prefect["status"] == "unknown"
    assert result.schedules == {}
    assert result.prefect_schedules == {}
    assert result.prefect["deployments"] == {}


def test_invalid_runtime_config_raises_config_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    config = tmp_path / "config" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("run: [\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="YAML"):
        overview.read_only_settings(tmp_path)


def test_catalog_languages_returns_empty_when_database_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(overview, "db_exists", lambda _path: True)

    def _no_connect(*_args: object, **_kwargs: object) -> object:
        raise OSError("locked")

    monkeypatch.setattr(overview, "connect_readonly", _no_connect)
    assert overview._catalog_languages(tmp_path) == []

    class _Broken:
        def execute(self, *_args: object, **_kwargs: object) -> object:
            raise OperationalError("no table")

        def close(self) -> None:
            return None

    monkeypatch.setattr(overview, "connect_readonly", lambda _path: _Broken())
    assert overview._catalog_languages(tmp_path) == []


def test_read_document_reports_broken_config_documents(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    assert overview._read_document(path) == {}

    path.write_text("", encoding="utf-8")
    assert overview._read_document(path) == {}

    path.write_text("a: [", encoding="utf-8")
    with pytest.raises(ConfigError, match="не удалось прочитать"):
        overview._read_document(path)

    path.write_text("- a\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="ожидался словарь"):
        overview._read_document(path)


def test_duration_helpers_render_hours_minutes_and_seconds() -> None:
    assert overview._duration_default(7200) == "2h"
    assert overview._duration_default(120) == "2m"
    assert overview._duration_default(45) == "45s"

    assert overview._duration_ru(None) == "—"
    assert overview._duration_ru("15m") == "15 мин"
    assert overview._duration_ru("2h") == "2 ч"
    assert overview._duration_ru("30s") == "30 с"
    assert overview._duration_ru("custom text") == "custom text"


def test_group_schedules_skips_broken_entries_and_marks_unknown_ticks() -> None:
    grouped = overview._group_schedules(
        {
            "broken": "not a mapping",
            "empty": {"schedule": ""},
            "number": {"schedule": 5},
            "cron": {"schedule": "*/5 * * * *"},
        }
    )

    assert grouped == {
        "unknown": ["empty", "number"],
        "*/5 * * * *": ["cron"],
    }


def test_tick_label_renders_manual_unknown_and_cron_values() -> None:
    assert overview._tick_label(None) == "manual"
    assert overview._tick_label({"schedule": "manual"}) == "manual"
    assert overview._tick_label({"manual": True}) == "manual"
    assert overview._tick_label({"active": False}) == "manual"
    assert overview._tick_label({"schedule": "*/5 * * * *"}) == "*/5 мин"
    assert overview._tick_label({"schedule": "0 * * * *"}) == "0 * * * *"
    assert overview._tick_label({}) == "—"


def test_production_group_handles_missing_and_broken_language_rows() -> None:
    editable = SimpleNamespace(
        run=SimpleNamespace(batch=1, interval="15m"),
        session=SimpleNamespace(queries=10, duration="30m"),
        delivery=SimpleNamespace(max_count=5),
    )
    runtime = SimpleNamespace(generator=SimpleNamespace(target=20, refill_at=2))

    without_languages = overview._production_group(runtime, editable, {})
    assert not any(row.key.startswith("languages.") for row in without_languages.rows)

    broken = overview._production_group(
        runtime,
        editable,
        {"languages": {"ru": "not a mapping", "en": {"title": "English", "stock_target": 7}}},
    )
    language_rows = [row for row in broken.rows if row.key.startswith("languages.")]
    assert [row.key for row in language_rows] == ["languages.en.stock_target"]
    assert language_rows[0].value == "7"


def test_secrets_group_renders_without_titles_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail() -> object:
        raise ConfigError("нет env")

    monkeypatch.setattr(overview, "load_titles_settings", _fail)
    generator = SimpleNamespace(model=None, judge_model=None)

    group = overview._secrets_llm_group(generator)

    values = {row.key: row.value for row in group.rows}
    assert values["OPENAI_BASE_URL"] == "из env"
    assert values["OPENAI_API_KEY"] == "не задан"
    assert values["TITLES_MODEL · GENERATOR_MODEL · GENERATOR_JUDGE_MODEL"] == "из env"


def test_step_views_returns_empty_when_the_service_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from content_factory.services import steps as steps_service

    monkeypatch.setattr(overview, "db_exists", lambda _path: True)

    def _fail(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("broken steps")

    monkeypatch.setattr(steps_service, "list_step_views", _fail)

    assert overview._profile_steps(tmp_path, SimpleNamespace(generator=object())) == []
