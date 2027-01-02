"""Read-only safe settings overview assembled from existing sources."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import (
    get_settings,
    load_generator_settings,
    load_titles_settings,
)
from content_factory.constants import (
    DB_DIR,
    DB_FILENAME,
    language_for_phrase,
    language_label,
)
from content_factory.db.connection import connect_readonly, db_exists
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import ConfigError
from content_factory.schemas.config.runtime import RuntimeConfig
from content_factory.schemas.settings.overview import (
    SettingGroup,
    SettingRow,
    SettingsOverviewResponse,
)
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
    production_payload = _production_payload(data_dir, runtime)
    payload.update(production_payload)
    payload["groups"] = _settings_groups(
        runtime=runtime,
        editable=editable,
        generator=generator,
        contract=contract,
        payload=payload,
        production_payload=production_payload,
    )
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
        "max_servers": generator.max_servers,
        "items_per_server": generator.items_per_server,
        "server_ready_timeout": generator.server_ready_timeout,
        "comfy_health_timeout": generator.comfy_health_timeout,
        "cold_start_timeout": generator.cold_start_timeout,
        "video_timeout": generator.video_timeout,
        "max_cost_per_hour": generator.max_cost_per_hour,
        "max_inet_cost_per_gb": generator.max_inet_cost_per_gb,
        "inet_down": generator.inet_down,
        "image_gb": generator.image_gb,
        "video_gb": generator.video_gb,
        "avg_video_min": generator.avg_video_min,
        "safety_frames": generator.safety_frames,
        "safety_threshold": generator.safety_threshold,
        "safety_nude_threshold": generator.safety_nude_threshold,
        "safety_frame_attempts": generator.safety_frame_attempts,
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
        "max_servers": generator.max_servers,
        "items_per_server": generator.items_per_server,
        "offer_refresh_seconds": generator.offer_refresh_seconds,
        "server_ready_timeout": generator.server_ready_timeout,
        "comfy_health_timeout": generator.comfy_health_timeout,
        "comfy_health_interval": generator.comfy_health_interval,
        "cold_start_timeout": generator.cold_start_timeout,
        "video_timeout": generator.video_timeout,
        "max_cost_per_hour": generator.max_cost_per_hour,
        "max_inet_cost_per_gb": generator.max_inet_cost_per_gb,
        "inet_down": generator.inet_down,
        "image_gb": generator.image_gb,
        "video_gb": generator.video_gb,
        "avg_video_min": generator.avg_video_min,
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


def _settings_groups(
    *,
    runtime: RuntimeConfig,
    editable: Any,
    generator: Any,
    contract: Mapping[str, Any],
    payload: Mapping[str, Any],
    production_payload: Mapping[str, Any],
) -> tuple[SettingGroup, ...]:
    """Build the six ordered read-only settings groups shown by the UI."""
    return (
        _production_group(runtime, editable, payload),
        _delivery_access_group(contract),
        _generator_qa_group(generator, contract),
        _steps_group(production_payload),
        _prefect_group(production_payload),
        _secrets_llm_group(generator),
    )


def _row(key: str, description: str, value: object, src: str) -> SettingRow:
    """Build one rendered setting row."""
    return SettingRow(key=key, description=description, value=str(value), src=src)


def _duration_ru(text: object) -> str:
    """Render a config duration such as ``15m`` in the Russian UI format."""
    raw = str(text or "").strip()
    if not raw:
        return "—"
    if raw.endswith("m"):
        return f"{raw[:-1]} мин"
    if raw.endswith("h"):
        return f"{raw[:-1]} ч"
    if raw.endswith("s"):
        return f"{raw[:-1]} с"
    return raw


def _production_group(
    runtime: RuntimeConfig,
    editable: Any,
    payload: Mapping[str, Any],
) -> SettingGroup:
    """Build the production config group."""
    rows = [
        _row("run.batch", "Размер батча сбора", editable.run.batch, "config"),
        _row(
            "run.interval",
            "Интервал тика (не cron Prefect)",
            _duration_ru(editable.run.interval),
            "config",
        ),
        _row(
            "session.queries / session.duration",
            "Запросы и длительность сессии",
            f"{editable.session.queries} / {_duration_ru(editable.session.duration)}",
            "config",
        ),
        _row(
            "generator.target / refill_at",
            "Цель добора и порог запуска добора",
            f"{runtime.generator.target} / {runtime.generator.refill_at}",
            "config",
        ),
    ]
    languages = payload.get("languages")
    if isinstance(languages, Mapping):
        for code in sorted(languages):
            entry = languages[code]
            if not isinstance(entry, Mapping):
                continue
            title = str(entry.get("title") or language_label(str(code)))
            rows.append(
                _row(
                    f"languages.{code}.stock_target",
                    f"Цель стока для {language_for_phrase(str(code), title)}",
                    entry.get("stock_target", "—"),
                    "config",
                )
            )
    rows.append(
        _row(
            "delivery.max_count",
            "Максимум видео в одном архиве",
            editable.delivery.max_count,
            "config",
        )
    )
    return SettingGroup(
        key="production",
        title="Производство",
        source="config.yaml · API",
        open=True,
        rows=tuple(rows),
    )


def _delivery_access_group(contract: Mapping[str, Any]) -> SettingGroup:
    """Build the delivery and access environment group."""
    delivery = contract.get("delivery", {})
    device = contract.get("device", {})
    rows = (
        _row(
            "CONTENT_FACTORY_DELIVERY_RETENTION_HOURS",
            "Срок хранения архива до автоудаления",
            f"{delivery.get('retention_hours', '—')} ч",
            "env",
        ),
        _row(
            "content link TTL",
            "Срок жизни ссылки выдачи",
            f"{device.get('link_ttl_hours', '—')} ч",
            "env",
        ),
        _row(
            "device cookie TTL",
            "Срок жизни cookie устройства",
            f"{device.get('ttl_days', '—')} дней",
            "env",
        ),
        _row(
            "CONTENT_FACTORY_DEVICE_GATE_ENABLED",
            "Проверка доступа к страницам и API",
            str(bool(device.get("gate_enabled"))).lower(),
            "env",
        ),
    )
    return SettingGroup(
        key="delivery_access",
        title="Выдача и доступ",
        source="env",
        open=True,
        rows=rows,
    )


def _generator_limits_rows(generator: Any) -> tuple[SettingRow, ...]:
    """Build the server, timeout, cost and estimate rows of the generator group."""
    return (
        _row(
            "GENERATOR_MAX_SERVERS / ITEMS_PER_SERVER",
            "Потолок серверов и роликов на сервер",
            f"{generator.max_servers} / {generator.items_per_server}",
            "env",
        ),
        _row(
            "server ready / health",
            "Ожидание сервера и проверка живости ComfyUI",
            f"{generator.server_ready_timeout} с / {generator.comfy_health_timeout} с",
            "env",
        ),
        _row(
            "cold start / video",
            "Первый ролик и ожидание задания видео",
            f"{generator.cold_start_timeout} с / {generator.video_timeout} с",
            "env",
        ),
        _row(
            "cost / inet",
            "Потолки цены сервера и интернета, скорость входящего канала",
            (
                f"${generator.max_cost_per_hour}/ч · "
                f"${generator.max_inet_cost_per_gb}/ГБ · {generator.inet_down} Мбит/с"
            ),
            "env",
        ),
        _row(
            "traffic / time estimates",
            "Оценки трафика и времени на ролик",
            f"{generator.image_gb} ГБ · {generator.video_gb} ГБ · {generator.avg_video_min} мин",
            "env",
        ),
    )


def _generator_safety_rows(
    generator: Any,
    safety: Mapping[str, Any],
) -> tuple[SettingRow, ...]:
    """Build the Clef safety rows of the generator group."""
    return (
        _row(
            "GENERATOR_SAFETY_ENABLED",
            "Clef-проверка кадров (FrameChecker)",
            str(bool(generator.safety_enabled)).lower(),
            "env",
        ),
        _row(
            "safety.frames / thr / nude",
            (
                f"{safety.get('frames', generator.safety_frames)} кадров "
                "(2–98% + последний); порог "
                f"{safety.get('threshold', generator.safety_threshold)}; nude "
                f"{safety.get('nude_threshold', generator.safety_nude_threshold)}"
            ),
            (
                f"{safety.get('frames', generator.safety_frames)} / "
                f"{safety.get('threshold', generator.safety_threshold)} / "
                f"{safety.get('nude_threshold', generator.safety_nude_threshold)}"
            ),
            "env",
        ),
        _row(
            "safety.attempts",
            "Попыток при срабатывании проверки",
            safety.get("frame_attempts", generator.safety_frame_attempts),
            "env",
        ),
    )


def _generator_qa_group(generator: Any, contract: Mapping[str, Any]) -> SettingGroup:
    """Build the generator and QA environment group."""
    safety = contract.get("safety", {})
    rows = _generator_limits_rows(generator) + _generator_safety_rows(generator, safety)
    return SettingGroup(
        key="generator_qa",
        title="Генератор и QA",
        source="env",
        open=True,
        rows=rows,
    )


def _step_row(
    step: str,
    steps: Mapping[str, Any],
    profile_steps: list[dict[str, Any]],
) -> dict[str, Any]:
    """Merge the step defaults with the first stored profile step row."""
    default = steps.get(step)
    merged = dict(default) if isinstance(default, Mapping) else {}
    for item in profile_steps:
        if item.get("step") == step:
            merged["mode"] = item.get("mode", merged.get("mode"))
            if step == "generation":
                merged["target"] = item.get("target", merged.get("target"))
                merged["refill_at"] = item.get("refill_at", merged.get("refill_at"))
            break
    return merged


def _steps_group(production_payload: Mapping[str, Any]) -> SettingGroup:
    """Build the steps and guard group from defaults and stored step rows."""
    steps = production_payload.get("steps")
    steps_map = steps if isinstance(steps, Mapping) else {}
    raw_rows = production_payload.get("profile_steps")
    profile_steps = raw_rows if isinstance(raw_rows, list) else []
    generation = _step_row("generation", steps_map, profile_steps)
    text = _step_row("text", steps_map, profile_steps)
    assembly = _step_row("assembly", steps_map, profile_steps)
    raw_guard = generation.get("guard")
    guard: Mapping[str, Any] = raw_guard if isinstance(raw_guard, Mapping) else {}
    max_errors = guard.get("max_errors", generation.get("max_errors", "—"))
    max_idle = guard.get("max_idle_ticks", generation.get("max_idle_ticks", "—"))
    text_mode = text.get("mode", "—")
    assembly_mode = assembly.get("mode", "—")
    text_value = (
        f"{text_mode} · limit {text.get('limit', '—')}"
        if text_mode == assembly_mode
        else (
            f"{text_mode}/{assembly_mode} · limit "
            f"{text.get('limit', '—')}/{assembly.get('limit', '—')}"
        )
    )
    rows = (
        _row(
            "generation",
            "Ручной дорогой шаг; план need + запас на брак",
            (
                f"{generation.get('mode', '—')} · target {generation.get('target', '—')} · "
                f"refill {generation.get('refill_at', '—')} · limit {generation.get('limit', '—')}"
            ),
            "БД",
        ),
        _row(
            "text / assembly",
            "Дешёвые шаги работают автоматически",
            text_value,
            "БД",
        ),
        _row(
            "guard",
            "Предохранитель: ошибки подряд и простой без прогресса",
            f"errors {max_errors} · idle {max_idle}",
            "БД",
        ),
    )
    return SettingGroup(
        key="steps_guard",
        title="Шаги и предохранитель",
        source="БД · API шагов",
        open=True,
        rows=rows,
    )


def _tick_label(view: object) -> str:
    """Render one Prefect schedule view as a short tick label."""
    if not isinstance(view, Mapping):
        return "manual"
    schedule = view.get("schedule")
    if schedule == "manual" or view.get("manual") is True:
        return "manual"
    if isinstance(schedule, str) and schedule:
        match = schedule.split()
        if match and match[0].startswith("*/") and match[0][2:].isdigit():
            return f"{match[0]} мин"
        return schedule
    if view.get("active") is False:
        return "manual"
    return "—"


def _prefect_group(production_payload: Mapping[str, Any]) -> SettingGroup:
    """Build Prefect schedule rows from the deployment overview."""
    prefect = production_payload.get("prefect")
    schedules = prefect.get("schedules") if isinstance(prefect, Mapping) else {}
    views = schedules if isinstance(schedules, Mapping) else {}

    def first(names: tuple[str, ...]) -> str:
        for name in names:
            if name in views:
                return _tick_label(views[name])
        return "—"

    rows = (
        _row(
            "collect / filter / download / queries",
            "Тики сбора, фильтра, скачивания и запросов",
            first(("collect", "filter", "download", "queries")),
            "prefect",
        ),
        _row(
            "titles",
            "Тик названий",
            first(("titles",)),
            "prefect",
        ),
    )
    return SettingGroup(
        key="prefect",
        title="Расписания Prefect",
        source="prefect.yaml",
        open=False,
        rows=rows,
    )


def _secrets_llm_group(generator: Any) -> SettingGroup:
    """Build the LLM and secrets group without exposing any secret value."""
    api_url = "из env"
    api_key_value = "не задан"
    titles_model = "из env"
    try:
        titles = load_titles_settings()
    except Exception:
        titles = None
    if titles is not None:
        api_url = titles.api_url
        api_key_value = "скрыт" if titles.api_key is not None else "не задан"
        titles_model = titles.model
    models = (
        " · ".join(
            value for value in (titles_model, generator.model, generator.judge_model) if value
        )
        or "из env"
    )
    rows = (
        _row("OPENAI_BASE_URL", "Адрес LLM-шлюза", api_url, "env"),
        _row(
            "OPENAI_API_KEY",
            "Ключ LLM; в интерфейсе не показывается",
            api_key_value,
            "env",
        ),
        _row(
            "TITLES_MODEL · GENERATOR_MODEL · GENERATOR_JUDGE_MODEL",
            "Модели задач: названия, писатель, судья Jade",
            models,
            "env",
        ),
        _row(
            "SUPPLIER_*",
            "Отбор видео; без задачи не меняем",
            "из env",
            "env",
        ),
    )
    return SettingGroup(
        key="secrets_llm",
        title="Секреты и LLM",
        source="env · только чтение",
        open=False,
        rows=rows,
    )


__all__ = ["read_only_settings"]
