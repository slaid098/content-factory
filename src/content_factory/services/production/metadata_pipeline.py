"""Pipeline stage contracts and read-only settings overview assembly.

Every stage contract is built from the loaded profile, effective step settings,
``prefect.yaml`` schedules and the check metadata registry; thresholds and
check values stay in the modules that own them.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from content_factory.config.runtime import default_config
from content_factory.config.settings import GeneratorSettings, Settings
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.profiles.checks import resolve_llm_artifact
from content_factory.schemas.profiles.delivery import TitleMode
from content_factory.schemas.profiles.pipeline import (
    PipelineCheckContract,
    PipelineStageContract,
)
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileInfo,
    ProfileType,
)
from content_factory.schemas.steps.settings import StepName, block_of, default_settings
from content_factory.services.production.metadata import (
    _default_generator_settings,
    _default_settings,
    _producer_dict,
    _source,
    _stage_schedule,
    check_contract,
    load_prefect_deployments,
)


def _generation_stage_prompts(producer: str, loaded: Any) -> list[str]:
    """Return the prompt links actually used by a generation producer."""
    if producer == "card":
        return []
    if producer == "uniq":
        return ["profile.yaml#engine_profile"]
    if producer == "vast":
        return ["prompt_template.txt", "looks.yaml", "negative_prompt.txt"]
    if producer == "script":
        return ["looks.yaml"]
    metadata = _producer_dict(producer)
    return list(metadata.get("prompts") or [])


def _check_block(check_id: str, stage: str | None) -> PipelineBlock | None:
    """Return the default pipeline block that owns one check."""
    if check_id == "clef":
        return PipelineBlock.GENERATION
    if check_id == "jade":
        return PipelineBlock.TEXT
    if check_id == "uniq_qc":
        return PipelineBlock.QC
    if check_id in {"mp4", "check_video", "image", "check_image", "sidecar"}:
        return PipelineBlock.ASSEMBLY
    from content_factory.services.production.qa import QA_FINAL, QA_SOURCE

    return {
        QA_SOURCE: PipelineBlock.GENERATION,
        QA_FINAL: PipelineBlock.ASSEMBLY,
        "text": PipelineBlock.TEXT,
        "qc": PipelineBlock.QC,
    }.get(stage or "")


def _fill_missing_context(result: dict[str, Any], key: str, value: Any) -> None:
    """Set one context field only when the check has no explicit value.

    Presence, not ``None`` or ``"unknown"``, marks explicit metadata: an
    independent check may explicitly report a missing deployment.
    """
    if key not in result:
        result[key] = value


def _has_own_context(check: Mapping[str, Any], schedule: Mapping[str, Any]) -> bool:
    """Return whether a check names its own flow or Prefect deployment."""
    own_flow = check.get("flow")
    own_deployment = check.get("prefect_deployment")
    stage_flow = schedule.get("flow")
    stage_deployment = schedule.get("prefect_deployment") or stage_flow
    if isinstance(own_flow, str) and own_flow and own_flow != stage_flow:
        return True
    return (
        isinstance(own_deployment, str)
        and bool(own_deployment)
        and own_deployment != stage_deployment
    )


def _with_check_context(entry: Mapping[str, Any], check_id: str) -> dict[str, Any]:
    """Fill missing flow/mode/schedule context from the owning default stage.

    Explicitly set fields (for example the independent ``titles`` flow) stay
    untouched; concrete profile stages fill remaining fields in
    :func:`_enrich_check`.
    """
    result = dict(entry)
    block = _check_block(check_id, result.get("stage"))
    if block is None:
        return result
    is_uniq = block in (PipelineBlock.UNIQ, PipelineBlock.QC)
    schedule = _stage_schedule(block, is_uniq)
    if _has_own_context(result, schedule):
        return result
    settings = default_settings("profile_0", _step_for_block(block), default_config().generator)
    context = {
        "flow": schedule.get("flow"),
        "mode": settings.mode,
        "schedule": schedule.get("schedule"),
        "cron": schedule.get("cron"),
        "tick": schedule.get("tick"),
        "active": schedule.get("active"),
        "schedule_active": schedule.get("schedule_active"),
        "schedule_status": schedule.get("schedule_status", "unknown"),
        "prefect_deployment": schedule.get("prefect_deployment"),
    }
    for key, value in context.items():
        _fill_missing_context(result, key, value)
    return result


def _step_for_block(block: PipelineBlock) -> StepName:
    """Return the production step owning one pipeline block."""
    for step in StepName:
        if block_of(step) is block:
            return step
    raise ProfileError(f"у блока pipeline {block.value!r} нет этапа производства")


def _step_settings_dict(settings: Any) -> dict[str, Any]:
    """Serialize one effective step settings row."""
    return {
        "mode": settings.mode.value,
        "target": settings.target,
        "refill_at": settings.refill_at,
        "limit": settings.limit,
        "max_errors": settings.max_errors,
        "max_idle_ticks": settings.max_idle_ticks,
    }


def _enrich_check(
    check: dict[str, Any],
    *,
    stage: PipelineBlock,
    schedule: Mapping[str, Any],
    mode: Any,
    producer: str | None,
    producers: tuple[str, ...],
) -> dict[str, Any]:
    """Fill missing check context from the owning stage without overwriting it."""
    mode_value = mode.value if hasattr(mode, "value") else mode
    prompts = tuple(check.get("prompts") or ())
    rubric_links = tuple(check.get("rubric_links") or ())
    context: dict[str, Any] = {
        "flow": schedule.get("flow"),
        "producer": producer,
        "producers": producers,
        "mode": mode_value,
        "schedule": schedule.get("schedule"),
        "cron": schedule.get("cron"),
        "tick": schedule.get("tick"),
        "active": schedule.get("active"),
        "schedule_active": schedule.get("schedule_active"),
        "schedule_status": schedule.get("schedule_status", "unknown"),
        "prefect_deployment": schedule.get("prefect_deployment"),
    }
    result = dict(check)
    if not result.get("stage"):
        result["stage"] = stage.value
    independent = _has_own_context(check, schedule)
    for key, value in context.items():
        if independent and key not in ("producer", "producers"):
            continue
        _fill_missing_context(result, key, value)
    if not result.get("prompt_links"):
        result["prompt_links"] = prompts
    if not result.get("rubric_links"):
        result["rubric_links"] = rubric_links
    return result


def _profile_producers(
    block: PipelineBlock,
    loaded: Any,
    is_uniq: bool,
) -> tuple[str | None, tuple[str, ...]]:
    """Return the primary producer and all producers of one profile stage."""
    layers = tuple(getattr(loaded, "production", ()) or ())
    if block is PipelineBlock.GENERATION and layers:
        producers = tuple(dict.fromkeys(layer.producer for layer in layers))
        return producers[0], producers
    if is_uniq and block in (PipelineBlock.UNIQ, PipelineBlock.QC):
        return "uniq", ("uniq",)
    return None, ()


def _profile_stage(
    block: PipelineBlock,
    info: ProfileInfo,
    loaded: Any,
    settings: Any,
    *,
    global_config: GeneratorConfig,
    path: Path | None = None,
    profile_checks: tuple[Any, ...] = (),
) -> PipelineStageContract:
    """Build one ordered stage contract of a concrete profile."""
    step = _step_for_block(block)
    is_uniq = info.method is ProductionMethod.UNIQUEIZATION
    layers = tuple(getattr(loaded, "production", ()) or ())
    producer, producers = _profile_producers(block, loaded, is_uniq)
    producer_meta = _producer_dict(producer) if producer else None
    schedule = _stage_schedule(block, is_uniq, path)
    default = default_settings(info.id, step, global_config)
    checks = _profile_checks(block, info, loaded, layers, profile_checks)
    prompts = _profile_stage_prompts(block, producer, info, loaded, profile_checks)
    rules = _profile_stage_rules(block, producer, info, loaded)
    engine = _profile_stage_engine(block, producer, loaded)
    name, description = _stage_labels(block)
    enriched = [
        _enrich_check(
            check,
            stage=block,
            schedule=schedule,
            mode=settings.mode,
            producer=producer,
            producers=producers,
        )
        for check in checks
    ]
    return PipelineStageContract.model_validate(
        {
            "id": block.value,
            "block": block.value,
            "step": step.value,
            "name": name,
            "description": description,
            "kind": "stage",
            "producer": producer,
            "producers": producers,
            "engine": engine,
            "mode": settings.mode,
            "default_mode": default.mode,
            "rules": rules,
            "thresholds": _profile_stage_thresholds(block, loaded, info),
            "prompts": prompts,
            "prompt_links": prompts,
            "rubric_links": _profile_stage_rubrics(block, loaded),
            "settings": _step_settings_dict(settings),
            "checks": enriched,
            "producer_metadata": producer_meta,
            **schedule,
        }
    )


def _stage_labels(block: PipelineBlock) -> tuple[str, str]:
    """Return the human name and description of a pipeline block."""
    labels = {
        PipelineBlock.GENERATION: ("Генерация", "Создание исходного контента профиля"),
        PipelineBlock.TEXT: ("Текст", "Написание и проверка текстовой карточки"),
        PipelineBlock.ASSEMBLY: ("Сборка", "Финальная сборка, проверка и публикация"),
        PipelineBlock.UNIQ: ("Уникализация", "Рендер копий внешним движком uniq"),
        PipelineBlock.QC: ("QC уникализации", "Независимая проверка копий перед очередями"),
    }
    return labels[block]


def _profile_stage_engine(block: PipelineBlock, producer: str | None, loaded: Any) -> str | None:
    """Return the engine label of one stage."""
    if block is PipelineBlock.GENERATION:
        if producer is None:
            return None
        return _producer_dict(producer).get("engine")
    if block is PipelineBlock.TEXT:
        return "llm"
    if block is PipelineBlock.ASSEMBLY:
        if getattr(loaded, "profile_type", None) is ProfileType.POSTS:
            return "PIL/JPEG"
        return "ffmpeg"
    if block is PipelineBlock.UNIQ:
        return "video-uniq-engine"
    if block is PipelineBlock.QC:
        return "ffprobe"
    return None


def _profile_stage_prompts(
    block: PipelineBlock,
    producer: str | None,
    info: ProfileInfo,
    loaded: Any,
    checks: tuple[Any, ...] = (),
) -> list[str]:
    """Return prompt and rubric links of one stage."""
    prompts: list[str]
    if block is PipelineBlock.GENERATION:
        prompts = list(_generation_stage_prompts(producer or "", loaded))
    elif block is PipelineBlock.TEXT:
        prompts = ["text_prompt.txt"]
        jade = getattr(loaded, "jade", None)
        if jade is not None and jade.rubric:
            prompts.append("profile:jade.rubric")
        else:
            prompts.append("jade.rubric")
    elif block is PipelineBlock.UNIQ:
        engine_profile = getattr(loaded, "engine_profile", None) or getattr(
            info, "engine_profile", None
        )
        prompts = [f"profile.yaml#engine_profile={engine_profile}"] if engine_profile else []
    else:
        prompts = []
    for check in checks:
        if _check_block_for_stage(check.stage) is block:
            for link in _check_prompt_links(check):
                if link not in prompts:
                    prompts.append(link)
    return prompts


def _profile_stage_rubrics(block: PipelineBlock, loaded: Any) -> list[str]:
    """Return rubric links of one stage."""
    if block is not PipelineBlock.TEXT:
        return []
    jade = getattr(loaded, "jade", None)
    if jade is not None and jade.rubric:
        return ["profile:jade.rubric"]
    return [_source("generator.jade:_RUBRIC")]


def _profile_stage_rules(
    block: PipelineBlock,
    producer: str | None,
    info: ProfileInfo,
    loaded: Any,
) -> list[str]:
    """Return human rules of one stage."""
    if block is PipelineBlock.GENERATION and producer:
        return list(_producer_dict(producer).get("rules") or [])
    if block is PipelineBlock.TEXT:
        return [
            "модель-писатель GENERATOR_MODEL и профиль text_model",
            "гейт Jade обязателен для текстового блока",
            "переписывание с обратной связью судьи",
        ]
    if block is PipelineBlock.ASSEMBLY:
        if info.profile_type is ProfileType.POSTS:
            return [
                "рендер текстовой карточки на фоне",
                "JPEG + JSON sidecar с подписью",
                "check_image и публикация в сток",
            ]
        return [
            "смешивание видео, текста и музыки",
            "check_video перед публикацией",
            "название по политике delivery.title",
        ]
    if block is PipelineBlock.UNIQ:
        return list(_producer_dict("uniq").get("rules") or [])
    if block is PipelineBlock.QC:
        return list(check_contract("uniq_qc").rules)
    return []


def _profile_stage_thresholds(
    block: PipelineBlock,
    loaded: Any,
    info: ProfileInfo,
) -> dict[str, Any]:
    """Return numeric limits that belong directly to one stage."""
    if block is PipelineBlock.GENERATION:
        thresholds: dict[str, Any] = {}
        if getattr(loaded, "audio_tracks", ()):
            thresholds["audio_tracks"] = len(loaded.audio_tracks)
        if info.width is not None:
            thresholds["width"] = info.width
        if info.height is not None:
            thresholds["height"] = info.height
        return thresholds
    if block is PipelineBlock.TEXT:
        return {"max_attempts": check_contract("jade", jade=getattr(loaded, "jade", None)).attempts}
    return {}


def _check_block_for_stage(stage: str) -> PipelineBlock | None:
    """Map a declarative check stage to the pipeline block that displays it."""
    mapping = {
        "generation": PipelineBlock.GENERATION,
        "source": PipelineBlock.GENERATION,
        "text": PipelineBlock.TEXT,
        "assembly": PipelineBlock.ASSEMBLY,
        "final": PipelineBlock.ASSEMBLY,
        "delivery": PipelineBlock.ASSEMBLY,
        "uniq": PipelineBlock.UNIQ,
        "qc": PipelineBlock.QC,
    }
    return mapping.get(stage)


def _check_prompt_links(check: Any) -> list[str]:
    """Return file links plus inline prompt anchors of one declarative check."""
    prompt_links = list(check.prompt_links)
    for field, has_value, link in (
        ("prompt", bool(check.prompt), check.prompt_link),
        ("questions", bool(check.questions), check.questions_link),
        ("criteria", bool(check.criteria or check.criteria_prompts), check.criteria_link),
        ("rubric", bool(check.rubric), check.rubric_link),
    ):
        if has_value and not link:
            inline = f"profile.yaml#checks.{check.id}.{field}"
            if inline not in prompt_links:
                prompt_links.append(inline)
    return prompt_links


def _profile_check_vision(check: Any, loaded: Any) -> bool:
    """Return whether a declarative check actually sends frames to a model."""
    if check.kind == "clef":
        return True
    if check.kind != "llm":
        return False
    return resolve_llm_artifact(check, loaded) == "video"


def _profile_check_descriptor(check: Any, loaded: Any) -> dict[str, Any]:
    """Build the read-only API descriptor of one declarative profile check."""
    prompt_links = _check_prompt_links(check)
    rubric_value = check.rubric or check.rubric_link
    if check.rubric_link:
        rubric_links = [check.rubric_link]
    elif check.rubric:
        rubric_links = [f"profile.yaml#checks.{check.id}.rubric"]
    else:
        rubric_links = []
    implementation = {
        "deterministic": "_run_deterministic",
        "clef": "verify_video",
        "llm": "_run_llm",
    }.get(check.kind, check.kind)
    thresholds: dict[str, Any] = dict(check.thresholds)
    if check.pass_score is not None:
        thresholds["pass_score"] = check.pass_score
    if check.param_frames is not None:
        thresholds["frames"] = check.param_frames
    descriptor: dict[str, Any] = {
        "id": check.id,
        "name": check.name or check.id,
        "description": check.description or f"Профильная проверка {check.id}",
        "kind": "check",
        "stage": check.stage,
        "engine": check.kind,
        "implementation": implementation,
        "source": _source("production.profile_checks"),
        "source_location": "content_factory.services.production.profile_checks",
        "vision": _profile_check_vision(check, loaded),
        "enabled": check.enabled,
        "profile_check": True,
        "thresholds": thresholds,
        "params": dict(check.params),
        "artifact": check.artifact,
        "questions": dict(check.questions),
        "question_ids": list(check.questions),
        "criteria": list(check.criteria),
        "criteria_link": check.criteria_link,
        "floors": dict(check.floors),
        "pass_score": check.pass_score,
        "frames": check.param_frames,
        "frame_count": check.param_frames,
        "attempts": check.param_attempts,
        "timeout_seconds": check.param_timeout,
        "model": check.model,
        "reasoning_effort": getattr(check, "reasoning_effort", None),
        "prompts": prompt_links,
        "prompt_links": prompt_links,
        "rubric": rubric_value,
        "rubric_links": rubric_links,
        "prompt": check.prompt,
    }
    if check.kind == "llm":
        descriptor["temperature"] = 0
    if check.criteria_prompts:
        descriptor["criteria_prompts"] = dict(check.criteria_prompts)
    return descriptor


def _pipeline_check(name: str, loaded: Any) -> PipelineCheckContract:
    """Return the canonical check metadata of one recipe QA name."""
    canonical = {"mp4": "check_video", "image": "check_image"}.get(name, name)
    if canonical == "jade":
        return check_contract("jade", jade=getattr(loaded, "jade", None), with_context=False)
    return check_contract(canonical, with_context=False)


def _param_positive_int(params: Mapping[str, object], key: str) -> int | None:
    """Read one positive integer from check params."""
    value = params.get(key)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _param_timeout(params: Mapping[str, object]) -> float | None:
    """Read one positive timeout from check params."""
    for key in ("timeout_seconds", "timeout"):
        value = params.get(key)
        if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
            return float(value)
    return None


def _db_check_adapter(record: Any) -> Any:
    """Convert a database check record into the descriptor shape."""
    if not hasattr(record, "check_id"):
        return record
    params = dict(getattr(record, "params", {}) or {})
    frames = getattr(record, "frames", None)
    attempts = getattr(record, "attempts", None)
    timeout = getattr(record, "timeout_seconds", None)
    check_id = str(record.check_id)
    prompt = getattr(record, "prompt", None)
    questions = dict(getattr(record, "questions", {}) or {})
    rubric = getattr(record, "rubric", None)
    criteria = tuple(getattr(record, "criteria", ()) or ())
    criteria_prompts = dict(getattr(record, "criteria_prompts", {}) or {})
    links = (
        (f"profile.yaml#checks.{check_id}.prompt", bool(prompt)),
        (f"profile.yaml#checks.{check_id}.questions", bool(questions)),
        (f"profile.yaml#checks.{check_id}.criteria", bool(criteria or criteria_prompts)),
        (f"profile.yaml#checks.{check_id}.rubric", bool(rubric)),
    )
    prompt_link, questions_link, criteria_link, rubric_link = (
        link if present else None for link, present in links
    )
    prompt_links = tuple(link for link, present in links if present)
    return SimpleNamespace(
        id=check_id,
        kind=record.kind,
        stage=record.stage,
        enabled=record.enabled,
        name=record.name,
        description=record.description,
        model=record.model,
        reasoning_effort=record.reasoning_effort,
        prompt=prompt,
        questions=questions,
        rubric=rubric,
        criteria=criteria,
        criteria_link=criteria_link,
        criteria_prompts=criteria_prompts,
        floors=dict(getattr(record, "floors", {}) or {}),
        pass_score=getattr(record, "pass_score", None),
        thresholds=dict(getattr(record, "thresholds", {}) or {}),
        params=params,
        artifact=getattr(record, "artifact", None),
        prompt_link=prompt_link,
        questions_link=questions_link,
        rubric_link=rubric_link,
        prompt_links=prompt_links,
        param_frames=frames if frames is not None else _param_positive_int(params, "frames"),
        param_attempts=(
            attempts if attempts is not None else _param_positive_int(params, "attempts")
        ),
        param_timeout=(timeout if timeout is not None else _param_timeout(params)),
    )


def _profile_checks(
    block: PipelineBlock,
    info: ProfileInfo,
    loaded: Any,
    layers: tuple[Any, ...],
    profile_checks: tuple[Any, ...] = (),
) -> list[dict[str, Any]]:
    """Build ordered check metadata of one profile stage."""
    checks: list[dict[str, Any]] = []
    from content_factory.services.production import qa as production_qa

    if block is PipelineBlock.GENERATION:
        for layer in layers:
            for name in layer.checks:
                stage = production_qa.resolve(name).stage
                if stage == production_qa.QA_SOURCE:
                    checks.append(_pipeline_check(name, loaded).model_dump(exclude_unset=True))
    elif block is PipelineBlock.ASSEMBLY:
        for layer in layers:
            for name in layer.checks:
                stage = production_qa.resolve(name).stage
                if stage == production_qa.QA_FINAL:
                    checks.append(_pipeline_check(name, loaded).model_dump(exclude_unset=True))
        if info.profile_type is ProfileType.POSTS:
            checks.append(
                check_contract("sidecar", with_context=False).model_dump(exclude_unset=True)
            )
        elif info.delivery.title.mode is TitleMode.GENERATED:
            checks.append(
                check_contract("titles", with_context=False).model_dump(exclude_unset=True)
            )
    elif block is PipelineBlock.QC:
        checks.append(check_contract("uniq_qc", with_context=False).model_dump(exclude_unset=True))
    for check in profile_checks:
        if _check_block_for_stage(check.stage) is block:
            checks.append(_profile_check_descriptor(check, loaded))
    return checks


def profile_pipeline(
    info: ProfileInfo,
    loaded: Any,
    step_settings: Mapping[StepName, Any],
    *,
    global_config: GeneratorConfig,
    path: Path | None = None,
    profile_checks: tuple[Any, ...] = (),
) -> tuple[PipelineStageContract, ...]:
    """Return the ordered pipeline stages with checks of one profile."""
    adapted = tuple(_db_check_adapter(check) for check in profile_checks)
    stages: list[PipelineStageContract] = []
    for block in info.pipeline:
        step = _step_for_block(block)
        effective = step_settings.get(step) or default_settings(info.id, step, global_config)
        stages.append(
            _profile_stage(
                block,
                info,
                loaded,
                effective,
                global_config=global_config,
                path=path,
                profile_checks=adapted,
            )
        )
    return tuple(stages)


def _static_stage_producer(block: PipelineBlock) -> tuple[str | None, tuple[str, ...]]:
    """Return the generic producer list of one static stage."""
    if block in (PipelineBlock.UNIQ, PipelineBlock.QC):
        return "uniq", ("uniq",)
    if block is PipelineBlock.GENERATION:
        return "vast", ("vast", "script", "card")
    return None, ()


def _static_stage_checks(block: PipelineBlock) -> list[dict[str, Any]]:
    """Return the static check metadata owned by one production stage."""
    if block is PipelineBlock.GENERATION:
        return [check_contract("clef", with_context=False).model_dump(exclude_unset=True)]
    if block is PipelineBlock.TEXT:
        return [check_contract("jade", with_context=False).model_dump(exclude_unset=True)]
    if block is PipelineBlock.QC:
        return [check_contract("uniq_qc", with_context=False).model_dump(exclude_unset=True)]
    if block is PipelineBlock.ASSEMBLY:
        return [
            check_contract("check_video", with_context=False).model_dump(exclude_unset=True),
            check_contract("check_image", with_context=False).model_dump(exclude_unset=True),
            check_contract("sidecar", with_context=False).model_dump(exclude_unset=True),
            check_contract("titles", with_context=False).model_dump(exclude_unset=True),
        ]
    return []


def _static_stage_contract(
    block: PipelineBlock,
    effective_config: GeneratorConfig,
    path: Path | None,
) -> PipelineStageContract:
    """Build the generic contract of one production stage."""
    step = _step_for_block(block)
    settings = default_settings("profile_0", step, effective_config)
    is_uniq = block in (PipelineBlock.UNIQ, PipelineBlock.QC)
    producer, producers = _static_stage_producer(block)
    name, description = _stage_labels(block)
    prompts = _static_stage_prompts(block, producer)
    schedule = _stage_schedule(block, is_uniq, path)
    checks = _static_stage_checks(block)
    enriched_checks = [
        _enrich_check(
            check,
            stage=block,
            schedule=schedule,
            mode=settings.mode,
            producer=producer,
            producers=producers,
        )
        for check in checks
    ]
    return PipelineStageContract.model_validate(
        {
            "id": block.value,
            "block": block.value,
            "step": step.value,
            "name": name,
            "description": description,
            "kind": "stage",
            "producer": producer,
            "producers": producers,
            "engine": _profile_stage_engine(
                block, producer, SimpleNamespace(profile_type=ProfileType.SHORTS)
            )
            if block is PipelineBlock.ASSEMBLY
            else _profile_stage_engine(block, producer, None),
            "mode": settings.mode,
            "default_mode": settings.mode,
            "rules": _profile_stage_rules(block, producer, _empty_info(), _StaticLoaded()),
            "thresholds": {},
            "prompts": prompts,
            "prompt_links": prompts,
            "rubric_links": (
                [_source("generator.jade:_RUBRIC")] if block is PipelineBlock.TEXT else []
            ),
            "settings": _step_settings_dict(settings),
            "checks": enriched_checks,
            **schedule,
        }
    )


def stage_contracts_metadata(
    config: GeneratorConfig | None = None,
    *,
    path: Path | None = None,
) -> tuple[PipelineStageContract, ...]:
    """Return default metadata of every production stage."""
    effective_config = config or default_config().generator
    blocks = (
        PipelineBlock.GENERATION,
        PipelineBlock.TEXT,
        PipelineBlock.ASSEMBLY,
        PipelineBlock.UNIQ,
        PipelineBlock.QC,
    )
    return tuple(_static_stage_contract(block, effective_config, path) for block in blocks)


def _static_stage_prompts(block: PipelineBlock, producer: str | None) -> list[str]:
    """Return prompt links of static stage metadata."""
    if block is PipelineBlock.GENERATION:
        return _generation_stage_prompts(producer or "", None)
    if block is PipelineBlock.TEXT:
        return ["text_prompt.txt", "jade.rubric"]
    if block is PipelineBlock.UNIQ:
        return ["profile.yaml#engine_profile"]
    if block is PipelineBlock.ASSEMBLY:
        return ["text_prompt.txt"]
    return []


class _StaticLoaded:
    """Minimal loaded-profile shape for static stage metadata."""

    profile_type = ProfileType.SHORTS
    jade = None
    audio_tracks: tuple[object, ...] = ()
    engine_profile = None


def _empty_info() -> ProfileInfo:
    """Return an empty profile shape used only for static stage metadata."""
    return ProfileInfo(
        id="profile_0",
        category="profile_0",
        name="profile_0",
        language="ru",
        niche="general",
        width=None,
        height=None,
        audio=False,
        dir=Path(),
        profile_type=ProfileType.SHORTS,
        method=ProductionMethod.GENERATION,
        pipeline=(PipelineBlock.GENERATION,),
    )


def prefect_overview(path: Path | None = None) -> dict[str, Any]:
    """Return all safe Prefect deployment schedules or an explicit unknown view."""
    deployments = load_prefect_deployments(path)
    if deployments is None:
        return {
            "available": False,
            "status": "unknown",
            "deployments": {},
            "schedules": {},
        }
    schedules = {
        name: {
            "name": name,
            "schedule": view.get("schedule"),
            "cron": view.get("cron"),
            "timezone": view.get("timezone"),
            "active": view.get("active"),
            "schedule_active": view.get("schedule_active"),
            "manual": view.get("manual"),
            "slug": view.get("slug"),
            "entrypoint": view.get("entrypoint"),
        }
        for name, view in deployments.items()
    }
    return {
        "available": True,
        "status": "known",
        "deployments": deployments,
        "schedules": schedules,
    }


def settings_contract(
    *,
    settings: Settings | None = None,
    generator: GeneratorSettings | None = None,
    runtime: Any | None = None,
) -> dict[str, Any]:
    """Return safe environment, device, delivery and safety values.

    Secret fields (API keys, tokens, Telegram values, database URL) are never
    read into the returned mapping.
    """
    resolved_settings = settings or _default_settings()
    resolved_generator = generator or _default_generator_settings()
    resolved_runtime = runtime or default_config()
    retention = resolved_settings.delivery_retention_hours
    return {
        "env": {
            "CONTENT_FACTORY_DELIVERY_RETENTION_HOURS": retention,
            "CONTENT_FACTORY_DEVICE_LINK_TTL_HOURS": resolved_settings.device_link_ttl_hours,
            "CONTENT_FACTORY_DEVICE_TTL_DAYS": resolved_settings.device_ttl_days,
            "CONTENT_FACTORY_DEVICE_GATE_ENABLED": resolved_settings.device_gate_enabled,
            "GENERATOR_RENT_POOL_SIZE": resolved_generator.rent_pool_size,
            "GENERATOR_SAFETY_ENABLED": resolved_generator.safety_enabled,
            "GENERATOR_SAFETY_FRAMES": resolved_generator.safety_frames,
            "GENERATOR_SAFETY_THRESHOLD": resolved_generator.safety_threshold,
            "GENERATOR_SAFETY_NUDE_THRESHOLD": resolved_generator.safety_nude_threshold,
            "GENERATOR_SAFETY_FRAME_ATTEMPTS": resolved_generator.safety_frame_attempts,
            "GENERATOR_COMFY_JOB_TIMEOUT": resolved_generator.comfy_job_timeout,
            "GENERATOR_COMFY_HEALTH_TIMEOUT": resolved_generator.comfy_health_timeout,
            "GENERATOR_MODEL": resolved_generator.model,
            "GENERATOR_JUDGE_MODEL": resolved_generator.judge_model,
        },
        "device": {
            "gate_enabled": resolved_settings.device_gate_enabled,
            "link_ttl_hours": resolved_settings.device_link_ttl_hours,
            "link_ttl_seconds": resolved_settings.device_link_ttl_hours * 3600,
            "ttl_days": resolved_settings.device_ttl_days,
            "cookie_secure": resolved_settings.device_cookie_secure,
        },
        "delivery": {
            "max_count": resolved_runtime.delivery.max_count,
            "retention_hours": retention,
            "retention_seconds": retention * 3600,
        },
        "safety": {
            "enabled": resolved_generator.safety_enabled,
            "frames": resolved_generator.safety_frames,
            "threshold": resolved_generator.safety_threshold,
            "nude_threshold": resolved_generator.safety_nude_threshold,
            "frame_attempts": resolved_generator.safety_frame_attempts,
            "job_timeout_seconds": resolved_generator.comfy_job_timeout,
            "health_timeout_seconds": resolved_generator.comfy_health_timeout,
            "rent_pool_size": resolved_generator.rent_pool_size,
        },
    }
