"""Read-only safe settings overview assembled from existing sources."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import get_settings, load_generator_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect_readonly, db_exists
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import ConfigError
from content_factory.schemas.config.runtime import RuntimeConfig
from content_factory.schemas.settings.overview import SettingsOverviewResponse
from content_factory.schemas.steps.settings import StepName, default_settings
from content_factory.services.production import metadata
from content_factory.services.settings.document import settings_path
from content_factory.services.settings.slice import settings_from_runtime


def read_only_settings(data_dir: Path) -> SettingsOverviewResponse:
    """Build the safe read-only overview without writing config or secrets.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.

    Returns:
        Safe values of runtime config, environment, generator, device, step
        defaults, Prefect schedules and registered check/stage metadata.

    Raises:
        ConfigError: The runtime config or generator environment is invalid.
    """
    path = settings_path(data_dir)
    runtime = load_runtime_config(path, seed=False)
    document = _read_document(path)
    editable = settings_from_runtime(runtime, document)
    generator = load_generator_settings()
    settings = get_settings()
    contract = metadata.settings_contract(
        settings=settings,
        generator=generator,
        runtime=runtime,
    )
    payload = _base_payload(data_dir, runtime, editable, generator, contract)
    payload.update(_production_payload(data_dir, runtime))
    return SettingsOverviewResponse(**payload)


def _base_payload(
    data_dir: Path,
    runtime: RuntimeConfig,
    editable: Any,
    generator: Any,
    contract: Mapping[str, Any],
) -> dict[str, Any]:
    """Build runtime, generator, environment and device parts of the overview."""
    languages = _languages(data_dir, runtime)
    views = _base_views(editable, runtime, contract)
    generator_view = _generator_view(runtime, generator)
    config_view = {
        "run": views["run"],
        "session": views["session"],
        "search": views["search"],
        "filter": views["filter"],
        "download": views["download"],
        "generator": {
            "target": runtime.generator.target,
            "refill_at": runtime.generator.refill_at,
        },
        "languages": languages,
        "delivery": {"max_count": editable.delivery.max_count},
    }
    return {
        **views,
        "config": config_view,
        "runtime": config_view,
        "generator": generator_view,
        "languages": languages,
        "device": contract["device"],
        "safety": contract["safety"],
        "env": contract["env"],
        "environment": contract["env"],
        "delivery_retention_hours": contract["delivery"]["retention_hours"],
        "device_gate_enabled": contract["device"]["gate_enabled"],
        "device_link_ttl_hours": contract["device"]["link_ttl_hours"],
        "link_ttl_hours": contract["device"]["link_ttl_hours"],
        "link_ttl_seconds": contract["device"]["link_ttl_seconds"],
        "device_ttl_days": contract["device"]["ttl_days"],
        "device_ttl_days_value": contract["device"]["ttl_days"],
        "rent_pool_size": generator.rent_pool_size,
        "safety_frames": generator.safety_frames,
        "safety_threshold": generator.safety_threshold,
        "safety_nude_threshold": generator.safety_nude_threshold,
        "safety_frame_attempts": generator.safety_frame_attempts,
        "comfy_job_timeout": generator.comfy_job_timeout,
        "comfy_health_timeout": generator.comfy_health_timeout,
    }


def _base_views(
    editable: Any,
    runtime: RuntimeConfig,
    contract: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Build editable runtime config, session, search, filter and delivery views."""
    run_view = {
        "batch": editable.run.batch,
        "interval": editable.run.interval,
        "max_duration": editable.run.max_duration,
        "pause_between_languages": _duration_default(runtime.run.pause_between_languages),
    }
    session_view = {
        "queries": editable.session.queries,
        "duration": editable.session.duration,
    }
    return {
        "run": run_view,
        "session": session_view,
        "search": {
            "max_queries": editable.search.max_queries,
            "scrolls": editable.search.scrolls,
        },
        "filter": {"max": editable.filter.max},
        "download": {"workers": editable.download.workers},
        "delivery": {
            "max_count": editable.delivery.max_count,
            "retention_hours": contract["delivery"]["retention_hours"],
            "retention_seconds": contract["delivery"]["retention_seconds"],
        },
    }


def _languages(data_dir: Path, runtime: RuntimeConfig) -> dict[str, dict[str, Any]]:
    """Combine configured languages with rows from the existing database."""
    languages: dict[str, dict[str, Any]] = {
        code: {"enabled": entry.enabled, "stock_target": entry.stock_target}
        for code, entry in runtime.languages.items()
    }
    for entry in _catalog_languages(data_dir):
        languages[entry[0]] = {
            "code": entry[0],
            "title": entry[1],
            "enabled": True,
            "stock_target": entry[2],
        }
    return languages


def _generator_view(runtime: RuntimeConfig, generator: Any) -> dict[str, Any]:
    """Build the safe generator settings view without secrets."""
    return {
        "target": runtime.generator.target,
        "refill_at": runtime.generator.refill_at,
        "rent_pool_size": generator.rent_pool_size,
        "videos_per_server": generator.videos_per_server,
        "max_servers": generator.max_servers,
        "offer_refresh_seconds": generator.offer_refresh_seconds,
        "server_ready_timeout": generator.server_ready_timeout,
        "comfy_health_timeout": generator.comfy_health_timeout,
        "comfy_job_timeout": generator.comfy_job_timeout,
        "comfy_health_interval": generator.comfy_health_interval,
        "max_cost_per_hour": generator.max_cost_per_hour,
        "stale_instance_hours": generator.stale_instance_hours,
        "safety_enabled": generator.safety_enabled,
        "safety_frames": generator.safety_frames,
        "safety_threshold": generator.safety_threshold,
        "safety_nude_threshold": generator.safety_nude_threshold,
        "safety_frame_attempts": generator.safety_frame_attempts,
        "model": generator.model,
        "judge_model": generator.judge_model,
    }


def _production_payload(data_dir: Path, runtime: RuntimeConfig) -> dict[str, Any]:
    """Build step, Prefect and metadata parts of the overview."""
    steps = _step_defaults(runtime)
    prefect = metadata.prefect_overview()
    prefect["by_tick"] = _group_schedules(prefect.get("schedules") or {})
    schedules = prefect.get("schedules") or {}
    checks = metadata.all_checks_metadata()
    producers = metadata.all_producers_metadata()
    stages = metadata.stage_contracts_metadata(runtime.generator)
    return {
        "steps": steps,
        "step_settings": steps,
        "step_defaults": steps,
        "profile_steps": _profile_steps(data_dir, runtime),
        "schedules": schedules,
        "prefect_schedules": schedules,
        "prefect": prefect,
        "checks": checks,
        "check_metadata": checks,
        "producers": producers,
        "stages": stages,
    }


def _catalog_languages(data_dir: Path) -> list[tuple[str, str, int]]:
    """Read language rows from the registry database without creating it."""
    db_path = data_dir / DB_DIR / DB_FILENAME
    if not db_exists(db_path):
        return []
    try:
        connection = connect_readonly(db_path)
    except (OSError, DatabaseError):
        return []
    try:
        rows = connection.execute(
            "SELECT code, title, stock_target FROM languages ORDER BY code"
        ).fetchall()
    except DatabaseError:
        return []
    finally:
        connection.close()
    return [(str(row["code"]), str(row["title"]), int(row["stock_target"])) for row in rows]


def _read_document(path: Path) -> Mapping[str, Any]:
    """Read the config document for source duration strings without seeding."""
    if not path.is_file():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as ex:
        raise ConfigError(f"не удалось прочитать файл конфигурации {path}: {ex}") from ex
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: ожидался словарь верхнего уровня")
    return raw


def _duration_default(seconds: float) -> str:
    """Format a runtime duration in seconds with the source-like suffix."""
    if seconds % 3600 == 0:
        return f"{int(seconds // 3600)}h"
    if seconds % 60 == 0:
        return f"{int(seconds // 60)}m"
    return f"{int(seconds)}s"


def _step_defaults(runtime: RuntimeConfig) -> dict[str, Any]:
    """Return the default settings of every production step."""
    result: dict[str, Any] = {}
    for step in StepName:
        settings = default_settings("profile_0", step, runtime.generator)
        result[step.value] = {
            "mode": settings.mode.value,
            "target": settings.target,
            "refill_at": settings.refill_at,
            "limit": settings.limit,
            "max_errors": settings.max_errors,
            "max_idle_ticks": settings.max_idle_ticks,
            "guard": {
                "max_errors": settings.max_errors,
                "max_idle_ticks": settings.max_idle_ticks,
            },
        }
    return result


def _profile_steps(data_dir: Path, runtime: RuntimeConfig) -> list[dict[str, Any]]:
    """Return effective step rows of existing profiles, empty on read failure."""
    from content_factory.services.steps import list_step_views

    db_path = data_dir / DB_DIR / DB_FILENAME
    if not db_exists(db_path):
        return []
    try:
        views = list_step_views(data_dir, runtime.generator)
    except Exception:
        return []
    return [view.model_dump(mode="json") for view in views]


def _group_schedules(schedules: Mapping[str, Any]) -> dict[str, list[str]]:
    """Group known deployment schedules by tick value."""
    grouped: dict[str, list[str]] = {}
    for name, view in schedules.items():
        if not isinstance(view, Mapping):
            continue
        tick = view.get("schedule")
        if not isinstance(tick, str) or not tick:
            tick = "unknown"
        grouped.setdefault(tick, []).append(name)
    return grouped


__all__ = ["read_only_settings"]
