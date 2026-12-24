"""Registry metadata of production stages and checks.

The registry does not keep a second copy of thresholds, frame sizes, criteria
or schedules: every value is read from the module, settings object or
``prefect.yaml`` that owns it. Registered producers and QA checks carry only
explicit metadata from :func:`register_check_metadata` or
:func:`register_producer_metadata`; missing or incomplete metadata fails
explicitly instead of showing a fabricated block.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from content_factory.config.settings import GeneratorSettings, Settings, get_settings
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.generator.jade import CRITERIA, FLOORS, PASS_SCORE
from content_factory.schemas.profiles.pipeline import PipelineCheckContract
from content_factory.schemas.profiles.registry import PipelineBlock
from content_factory.schemas.steps.settings import StepMode
from content_factory.services.production.metadata_prefect import (
    deployment_view,
    load_prefect_deployments,
)

_SOURCE_PREFIX = "content_factory.services."
_KNOWN_CHECK_IDS = (
    "clef",
    "mp4",
    "check_video",
    "image",
    "check_image",
    "jade",
    "titles",
    "sidecar",
)
_KNOWN_PRODUCERS = ("vast", "script", "card")
_MAX_CAPTION_BYTES = 4096
_CUSTOM_CHECKS: dict[str, dict[str, Any]] = {}
_CUSTOM_PRODUCERS: dict[str, dict[str, Any]] = {}


def _model_defaults[T: (GeneratorSettings, Settings)](model: type[T]) -> T:
    """Build a settings model from its declared field defaults only."""
    values = {
        name: field.get_default(call_default_factory=True)
        for name, field in model.model_fields.items()
        if not field.is_required()
    }
    return model.model_construct(**values)


def _default_generator_settings() -> GeneratorSettings:
    """Return generator settings, falling back to declared defaults on bad env."""
    try:
        return GeneratorSettings()
    except Exception:
        return _model_defaults(GeneratorSettings)


def _default_settings() -> Settings:
    """Return process settings, falling back to declared defaults on bad env."""
    try:
        return get_settings()
    except Exception:
        return _model_defaults(Settings)


def _source(value: str) -> str:
    """Return the dotted module path of a source location."""
    return f"{_SOURCE_PREFIX}{value}"


def _clef_thresholds(settings: Any, questions: Mapping[str, Any]) -> dict[str, float]:
    """Return the generic and per-question thresholds of Clef."""
    return {
        "default": settings.safety_threshold,
        "safety_threshold": settings.safety_threshold,
        "nude": settings.safety_nude_threshold,
        "safety_nude_threshold": settings.safety_nude_threshold,
        **{
            key: (settings.safety_nude_threshold if key == "nude" else settings.safety_threshold)
            for key in questions
        },
    }


def _clef_frames(generator_safety: Any) -> dict[str, Any]:
    """Return frame sampling metadata from the safety module."""
    return {
        "frame_points": {
            "first_ratio": generator_safety._FIRST_FRAME_RATIO,
            "last_ratio": generator_safety._LAST_FRAME_RATIO,
            "last_gap": generator_safety._LAST_FRAME_GAP,
            "short_duration": generator_safety._SHORT_DURATION,
            "include_last": True,
        },
        "frame_range": {
            "start_ratio": generator_safety._FIRST_FRAME_RATIO,
            "end_ratio": generator_safety._LAST_FRAME_RATIO,
            "start_percent": round(generator_safety._FIRST_FRAME_RATIO * 100),
            "end_percent": round(generator_safety._LAST_FRAME_RATIO * 100),
            "last_frame": True,
            "last_gap": generator_safety._LAST_FRAME_GAP,
        },
        "frame_ratios": [generator_safety._FIRST_FRAME_RATIO, generator_safety._LAST_FRAME_RATIO],
        "last_frame": True,
    }


def _clef_contract() -> dict[str, Any]:
    """Build the Clef FrameChecker metadata from its module and settings."""
    from content_factory.services.generator import clef as generator_clef
    from content_factory.services.generator import safety as generator_safety

    settings = _default_generator_settings()
    questions = dict(generator_clef.QUESTIONS)
    thresholds = _clef_thresholds(settings, questions)
    frames = _clef_frames(generator_safety)
    return {
        "id": "clef",
        "name": "Clef FrameChecker",
        "description": "Покадровая проверка исходника Clef до наложения текста",
        "kind": "check",
        "stage": "source",
        "engine": "clef",
        "implementation": "FrameChecker",
        "source": _source("generator.safety"),
        "vision": True,
        "rules": [
            "preflight синтетического кадра до аренды сервера",
            f"проверяется до {settings.safety_frames} кадров: "
            f"{generator_safety._FIRST_FRAME_RATIO:.0%}–"
            f"{generator_safety._LAST_FRAME_RATIO:.0%} + последний кадр",
            "кадр последнего кадра: duration - gap",
            "порог общего вопроса и отдельный порог nude",
            "ошибка Clef закрывает видео (fail-closed)",
        ],
        "thresholds": thresholds,
        "threshold": settings.safety_threshold,
        "nude_threshold": settings.safety_nude_threshold,
        "questions": questions,
        "question_ids": list(questions),
        "frames": settings.safety_frames,
        "frame_count": settings.safety_frames,
        **frames,
        "preflight": True,
        "attempts": settings.safety_frame_attempts,
        "timeout_seconds": generator_safety._SAFETY_TIMEOUT,
        "model": settings.clef_model,
        "prompts": [],
        "config": {
            "enabled": "GENERATOR_SAFETY_ENABLED",
            "frames": "GENERATOR_SAFETY_FRAMES",
            "threshold": "GENERATOR_SAFETY_THRESHOLD",
            "nude_threshold": "GENERATOR_SAFETY_NUDE_THRESHOLD",
            "attempts": "GENERATOR_SAFETY_FRAME_ATTEMPTS",
        },
    }


def _mp4_contract(check_id: str = "mp4") -> dict[str, Any]:
    """Build the video check metadata from the check_video module."""
    from content_factory.services.generator import qa as generator_qa

    return {
        "id": check_id,
        "name": "check_video",
        "description": "Проверка финального mp4 через ffprobe: размер, потоки, кадр и длительность",
        "kind": "check",
        "stage": "final",
        "engine": "ffprobe",
        "implementation": "check_video",
        "source": _source("generator.qa"),
        "vision": False,
        "rules": [
            f"файл не меньше {generator_qa._MIN_BYTES // 1024} KiB",
            "обязателен видеопоток",
            "аудиодорожка обязательна, если у профиля включён audio",
            "ширина и высота совпадают с профилем",
            f"длительность в допуске ±max({generator_qa._MIN_DURATION_TOLERANCE:g} с, "
            f"{generator_qa._DURATION_RATIO:.0%})",
        ],
        "thresholds": {
            "min_bytes": generator_qa._MIN_BYTES,
            "min_kib": generator_qa._MIN_BYTES // 1024,
            "duration_ratio": generator_qa._DURATION_RATIO,
            "min_duration_tolerance": generator_qa._MIN_DURATION_TOLERANCE,
        },
        "min_bytes": generator_qa._MIN_BYTES,
        "min_kib": generator_qa._MIN_BYTES // 1024,
        "require_video": True,
        "require_audio": "if_profile_audio",
        "exact_size": True,
        "duration_tolerance": {
            "min_seconds": generator_qa._MIN_DURATION_TOLERANCE,
            "ratio": generator_qa._DURATION_RATIO,
            "formula": "max(min_seconds, expected_seconds * ratio)",
        },
        "aliases": ["check_video"] if check_id == "mp4" else ["mp4"],
        "function": "check_video",
        "prompts": [],
    }


def _image_contract(check_id: str = "image") -> dict[str, Any]:
    """Build the photo check metadata from check_image."""
    return {
        "id": check_id,
        "name": "check_image",
        "description": "Проверка финального JPEG: не пустой, читаемый JPEG точного размера",
        "kind": "check",
        "stage": "final",
        "engine": "PIL",
        "implementation": "check_image",
        "source": _source("generator.qa"),
        "vision": False,
        "rules": [
            "файл не пустой",
            "формат JPEG",
            "ширина и высота точно совпадают с профилем",
            "vision-проверок изображения нет",
        ],
        "thresholds": {"exact_size": True, "format": "JPEG", "non_empty": True},
        "jpeg": True,
        "exact_size": True,
        "non_empty": True,
        "vision_checks": False,
        "aliases": ["check_image"] if check_id == "image" else ["image"],
        "function": "check_image",
        "prompts": [],
    }


def _jade_contract(jade: Any | None = None) -> dict[str, Any]:
    """Build Jade metadata from the shared schema and profile overrides."""
    from content_factory.services.generator import jade as jade_service
    from content_factory.services.generator import texts as generator_texts

    settings = _default_generator_settings()
    floors = dict(FLOORS)
    pass_score = PASS_SCORE
    model = settings.judge_model
    rubric = _source("generator.jade:_RUBRIC")
    rubric_prompt = "jade.rubric"
    if jade is not None:
        floors = dict(jade.floors or FLOORS)
        pass_score = jade.pass_score
        if jade.model:
            model = jade.model
        if jade.rubric:
            rubric = "profile:jade.rubric"
            rubric_prompt = rubric
    criteria = list(CRITERIA)
    return {
        "id": "jade",
        "name": "Jade",
        "description": "Независимый судья оценивает текст карточки по семи критериям",
        "kind": "gate",
        "stage": "text",
        "engine": "llm-judge",
        "implementation": "judge_card",
        "source": _source("generator.jade"),
        "vision": False,
        "model": model,
        "temperature": 0,
        "criteria": criteria,
        "floors": floors,
        "pass_score": pass_score,
        "attempts": generator_texts._TEXT_ATTEMPTS,
        "thresholds": {
            "pass_score": pass_score,
            "criteria_max": jade_service._MAX_CRITERION,
            "floors": floors,
        },
        "rubric": rubric,
        "prompts": ["text_prompt.txt", rubric_prompt],
        "prompt_links": ["text_prompt.txt", rubric_prompt],
        "rubric_links": [rubric],
        "function": "judge_card",
        "rules": [
            "7 критериев: " + ", ".join(criteria),
            f"порог общего балла {pass_score}",
            f"минимумы критериев: {floors}",
            f"до {generator_texts._TEXT_ATTEMPTS} попыток с обратной связью судьи",
            "отклонённый текст не публикуется",
        ],
        "source_location": "content_factory.services.generator.jade:judge_card",
    }


def _titles_contract() -> dict[str, Any]:
    """Build the titles/sidecar metadata from the title modules."""
    from content_factory.services.titles import client as titles_client
    from content_factory.services.titles import text as titles_text

    view = deployment_view("titles")
    return {
        "id": "titles",
        "name": "Названия",
        "description": "Генерация уникального названия по кадрам и проверка письменности языка",
        "kind": "check",
        "stage": "delivery",
        "engine": "llm-vision",
        "implementation": "validate_title",
        "source": _source("titles.text"),
        "vision": True,
        "flow": "titles",
        "mode": StepMode.AUTO,
        "schedule": view.get("schedule"),
        "cron": view.get("cron"),
        "tick": view.get("tick"),
        "active": view.get("active"),
        "schedule_active": view.get("schedule_active"),
        "schedule_status": view.get("schedule_status", "unknown"),
        "prefect_deployment": view.get("prefect_deployment", "titles"),
        "rules": [
            f"длина {titles_text._TITLE_MIN_LENGTH}–{titles_text._TITLE_MAX_LENGTH} символов",
            f"{titles_text._TITLE_MIN_WORDS}–{titles_text._TITLE_MAX_WORDS} слов",
            "только письменность целевого языка",
            "запрещены ссылки, хэштеги, эмодзи и общие слова",
            "варианты ответа модели: "
            f"{titles_client._TITLES_IN_RESPONSE}, попыток: {titles_client._ATTEMPTS}",
            "sidecar названия хранится рядом с файлом",
        ],
        "thresholds": {
            "min_length": titles_text._TITLE_MIN_LENGTH,
            "max_length": titles_text._TITLE_MAX_LENGTH,
            "min_chars": titles_text._TITLE_MIN_LENGTH,
            "max_chars": titles_text._TITLE_MAX_LENGTH,
            "min_words": titles_text._TITLE_MIN_WORDS,
            "max_words": titles_text._TITLE_MAX_WORDS,
            "options": titles_client._TITLES_IN_RESPONSE,
        },
        "min_length": titles_text._TITLE_MIN_LENGTH,
        "max_length": titles_text._TITLE_MAX_LENGTH,
        "min_chars": titles_text._TITLE_MIN_LENGTH,
        "max_chars": titles_text._TITLE_MAX_LENGTH,
        "min_words": titles_text._TITLE_MIN_WORDS,
        "max_words": titles_text._TITLE_MAX_WORDS,
        "prompts": ["delivery.title.rules", "GENERAL_TITLE_RULES"],
        "prompt_links": ["delivery.title.rules", "GENERAL_TITLE_RULES"],
        "rubric_links": [],
        "sidecar": True,
        "function": "validate_title",
        "source_location": _source("titles.client:GENERAL_TITLE_RULES"),
    }


def _sidecar_contract() -> dict[str, Any]:
    """Build the post caption sidecar metadata without legacy modules."""
    return {
        "id": "sidecar",
        "name": "Sidecar подписи",
        "description": "JSON-подпись поста рядом с JPEG содержит текст карточки",
        "kind": "artifact",
        "stage": "assembly",
        "engine": "json",
        "implementation": "SidecarCube",
        "source": _source("cubes.sidecar"),
        "vision": False,
        "rules": [
            "финальный JPEG + JSON sidecar с ключом text",
            f"подпись не больше {_MAX_CAPTION_BYTES} байт UTF-8",
            "текст sidecar совпадает с текстом на карточке",
        ],
        "thresholds": {"max_caption_bytes": _MAX_CAPTION_BYTES},
        "prompts": ["text_prompt.txt"],
        "prompt_links": ["text_prompt.txt"],
        "rubric_links": [],
        "sidecar": True,
        "format": "json",
        "function": "SidecarCube",
        "prompt": "text_prompt.txt",
    }


_CHECK_BUILDERS = {
    "clef": _clef_contract,
    "mp4": lambda: _mp4_contract("mp4"),
    "check_video": lambda: _mp4_contract("check_video"),
    "image": lambda: _image_contract("image"),
    "check_image": lambda: _image_contract("check_image"),
    "jade": _jade_contract,
    "titles": _titles_contract,
    "sidecar": _sidecar_contract,
}


def _missing_check_fields(data: Mapping[str, Any], *, require_context: bool) -> list[str]:
    """Return required check metadata fields missing from *data*."""
    missing: list[str] = []
    for key in ("name", "description", "engine"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            missing.append(key)
    if not data.get("rules"):
        missing.append("rules")
    thresholds = data.get("thresholds")
    if not isinstance(thresholds, Mapping) or not thresholds:
        missing.append("thresholds")
    if require_context:
        flow = data.get("flow")
        if not isinstance(flow, str) or not flow.strip():
            missing.append("flow")
        if data.get("mode") is None:
            missing.append("mode")
    return missing


def _validated_check_contract(
    data: Mapping[str, Any],
    check_id: str,
    *,
    require_context: bool,
) -> PipelineCheckContract:
    """Validate explicit check metadata and fail on incomplete entries."""
    missing = _missing_check_fields(data, require_context=require_context)
    if missing:
        raise ProfileError(f"неполные метаданные проверки {check_id!r}: нет {', '.join(missing)}")
    try:
        return PipelineCheckContract.model_validate(data)
    except ValidationError as ex:
        raise ProfileError(f"некорректные метаданные проверки {check_id!r}: {ex}") from ex


def register_check_metadata(
    check_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    stage: str | None = None,
    **fields: Any,
) -> PipelineCheckContract:
    """Register or extend the metadata of a check explicitly."""
    clean = check_id.strip()
    if not clean:
        raise ProfileError("пустой id метаданных проверки")
    entry = dict(_CUSTOM_CHECKS.get(clean) or {})
    entry["id"] = clean
    if name is not None:
        entry["name"] = name
    entry.setdefault("name", clean)
    if description is not None:
        entry["description"] = description
    elif "description" not in entry:
        entry["description"] = ""
    entry["kind"] = fields.pop("kind", entry.get("kind", "check"))
    if stage is not None:
        entry["stage"] = stage
    entry.update(fields)
    _CUSTOM_CHECKS[clean] = entry
    return PipelineCheckContract.model_validate(entry)


def check_block_for_stage(stage: str) -> PipelineBlock | None:
    """Map a declarative check stage to the pipeline block that displays it.

    Checks of stages that no longer own a pipeline block are shown on the
    final assembly stage, so their metadata never disappears silently.
    """
    blocks = {
        "generation": PipelineBlock.GENERATION,
        "source": PipelineBlock.GENERATION,
        "text": PipelineBlock.TEXT,
        "assembly": PipelineBlock.ASSEMBLY,
        "final": PipelineBlock.ASSEMBLY,
        "delivery": PipelineBlock.ASSEMBLY,
    }
    return blocks.get(stage, PipelineBlock.ASSEMBLY if stage else None)


def check_contract(
    check_id: str,
    *,
    jade: Any | None = None,
    with_context: bool = True,
) -> PipelineCheckContract:
    """Return the metadata of one check, failing explicitly when absent.

    Raises:
        ProfileError: No metadata of *check_id* is registered or it is incomplete.
    """
    from content_factory.services.production.metadata_pipeline import _with_check_context

    clean = check_id.strip()
    if not clean:
        raise ProfileError("пустой id проверки")
    if clean in _CUSTOM_CHECKS:
        data: Mapping[str, Any] = _CUSTOM_CHECKS[clean]
    else:
        builder = _CHECK_BUILDERS.get(clean)
        if builder is None:
            raise ProfileError(f"нет метаданных проверки {clean!r}")
        data = _jade_contract(jade) if clean == "jade" else builder()
    if with_context:
        data = _with_check_context(data, clean)
    return _validated_check_contract(data, clean, require_context=with_context)


def unregister_check_metadata(name: str) -> None:
    """Drop explicit metadata of a check removed by a registry reset."""
    clean = name.strip()
    if clean and clean not in _KNOWN_CHECK_IDS:
        _CUSTOM_CHECKS.pop(clean, None)


def unregister_producer_metadata(name: str) -> None:
    """Drop explicit metadata of a producer removed by a registry reset."""
    clean = name.strip()
    if clean and clean not in _KNOWN_PRODUCERS:
        _CUSTOM_PRODUCERS.pop(clean, None)


def _vast_producer() -> dict[str, Any]:
    """Return metadata of the Vast + ComfyUI producer."""
    return {
        "id": "vast",
        "name": "Vast + ComfyUI",
        "description": "Генерация видео на арендованном сервере Vast.ai через ComfyUI",
        "kind": "producer",
        "engine": "vast+comfyui",
        "outputs": ["video"],
        "rules": [
            "один сервер за раз (GENERATOR_RENT_POOL_SIZE)",
            "сервер жив только при ответе /system_stats и результате задания",
            "исходник проверяется Clef до наложения текста",
        ],
        "prompts": ["prompt_template.txt", "looks.yaml", "negative_prompt.txt"],
    }


def _script_producer() -> dict[str, Any]:
    """Return metadata of the script producer."""
    return {
        "id": "script",
        "name": "Script",
        "description": "Программная генерация коротких видео на CPU без аренды GPU",
        "kind": "producer",
        "engine": "ffmpeg/python",
        "outputs": ["video"],
        "rules": ["локальная генерация без Vast", "финальный mp4 проверяется check_video"],
        "prompts": ["looks.yaml"],
    }


def _card_producer() -> dict[str, Any]:
    """Return metadata of the card producer."""
    return {
        "id": "card",
        "name": "Card",
        "description": "Фоновая обложка фото-поста: однотонный canvas профиля",
        "kind": "producer",
        "engine": "PIL",
        "outputs": ["photo"],
        "rules": [
            "обложка (фон) фото-поста",
            "подпись JSON добавляет этап сборки",
            "image-промптов и vision-QA пока нет",
        ],
        "prompts": [],
    }


_PRODUCER_BUILDERS = {
    "vast": _vast_producer,
    "script": _script_producer,
    "card": _card_producer,
}


def _producer_dict(name: str) -> dict[str, Any]:
    """Build metadata of one registered producer or fail explicitly."""
    if name in _CUSTOM_PRODUCERS:
        data = dict(_CUSTOM_PRODUCERS[name])
    else:
        builder = _PRODUCER_BUILDERS.get(name)
        if builder is None:
            raise ProfileError(f"нет метаданных producer {name!r}")
        data = builder()
    missing: list[str] = []
    for key in ("name", "description", "engine"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            missing.append(key)
    if not data.get("outputs"):
        missing.append("outputs")
    if not data.get("rules"):
        missing.append("rules")
    if missing:
        raise ProfileError(f"неполные метаданные producer {name!r}: нет {', '.join(missing)}")
    return data


def register_producer_metadata(
    producer_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    **fields: Any,
) -> PipelineCheckContract:
    """Register or extend the metadata of a producer/stage explicitly."""
    clean = producer_id.strip()
    if not clean:
        raise ProfileError("пустой id метаданных producer")
    entry = dict(_CUSTOM_PRODUCERS.get(clean) or {})
    entry["id"] = clean
    if name is not None:
        entry["name"] = name
    entry.setdefault("name", clean)
    if description is not None:
        entry["description"] = description
    elif "description" not in entry:
        entry["description"] = ""
    entry["kind"] = fields.pop("kind", entry.get("kind", "producer"))
    entry.update(fields)
    _CUSTOM_PRODUCERS[clean] = entry
    return PipelineCheckContract.model_validate(entry)


def has_producer_metadata(name: str) -> bool:
    """Return whether producer metadata is registered for *name*."""
    clean = name.strip()
    return bool(clean) and (clean in _CUSTOM_PRODUCERS or clean in _PRODUCER_BUILDERS)


def producer_contract(producer: str) -> PipelineCheckContract:
    """Return the metadata of one producer, failing explicitly when absent."""
    return PipelineCheckContract.model_validate(_producer_dict(producer.strip()))


def all_checks_metadata() -> dict[str, PipelineCheckContract]:
    """Return metadata of every registered check and built-in gate."""
    from content_factory.services.production import qa as production_qa

    names: set[str] = set(_KNOWN_CHECK_IDS)
    names.update(production_qa.available())
    names.update(production_qa.default_checks().available())
    names.update(_CUSTOM_CHECKS)
    result: dict[str, PipelineCheckContract] = {}
    for name in sorted(names):
        result[name] = check_contract(name)
    return result


def all_producers_metadata() -> dict[str, PipelineCheckContract]:
    """Return metadata of every producer that still owns production metadata."""
    from content_factory.services.production import registry

    # Producer metadata is static until the profile-model slice; the process
    # registry may still hold test injections.
    names: set[str] = set(_PRODUCER_BUILDERS)
    names.update(registry.available())
    names.update(_CUSTOM_PRODUCERS)
    return {name: producer_contract(name) for name in sorted(names)}


def profile_pipeline(
    info: Any,
    loaded: Any,
    step_settings: Any,
    *,
    global_config: Any,
    path: Path | None = None,
    profile_checks: Any = (),
) -> tuple[Any, ...]:
    """Return the ordered pipeline stages and checks of one profile."""
    from content_factory.services.production.metadata_pipeline import (
        profile_pipeline as _impl,
    )

    return _impl(
        info,
        loaded,
        step_settings,
        global_config=global_config,
        path=path,
        profile_checks=profile_checks,
    )


def stage_contracts_metadata(
    config: Any | None = None,
    *,
    path: Path | None = None,
) -> tuple[Any, ...]:
    """Return default metadata of every production stage."""
    from content_factory.services.production.metadata_pipeline import (
        stage_contracts_metadata as _impl,
    )

    return _impl(config=config, path=path)


def prefect_overview(path: Path | None = None) -> dict[str, Any]:
    """Return all safe Prefect deployment schedules or an explicit unknown view."""
    from content_factory.services.production.metadata_pipeline import (
        prefect_overview as _impl,
    )

    return _impl(path)


def settings_contract(
    *,
    settings: Any | None = None,
    generator: Any | None = None,
    runtime: Any | None = None,
) -> dict[str, Any]:
    """Return safe environment, device, delivery and safety values."""
    from content_factory.services.production.metadata_pipeline import (
        settings_contract as _impl,
    )

    return _impl(settings=settings, generator=generator, runtime=runtime)


__all__ = [
    "all_checks_metadata",
    "all_producers_metadata",
    "check_block_for_stage",
    "check_contract",
    "deployment_view",
    "has_producer_metadata",
    "load_prefect_deployments",
    "prefect_overview",
    "producer_contract",
    "profile_pipeline",
    "register_check_metadata",
    "register_producer_metadata",
    "settings_contract",
    "stage_contracts_metadata",
    "unregister_check_metadata",
    "unregister_producer_metadata",
]
