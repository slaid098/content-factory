"""Read-only recipe and check views of generator profiles."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, TypeGuard

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.api import (
    ProfileRecipe,
    ProfileRecipeCheck,
    ProfileRecipeStep,
    ProfileRecipeVariant,
)
from content_factory.schemas.profiles.checks import ProfileCheck
from content_factory.schemas.profiles.registry import ProfileInfo
from content_factory.services import production
from content_factory.services.cubes import plan_variants
from content_factory.services.profiles.prompt_store import load_profile_checks
from content_factory.services.profiles.registry import _read_yaml
from content_factory.utils.profile_checks import read_profile_checks

_CONTRACT_CHECK_ALIASES = {"mp4": "check_video", "image": "check_image"}
_SAFE_CHECK_PARAM_NUMBERS = frozenset(
    {
        "width",
        "height",
        "fps",
        "min_bytes",
        "frames",
        "attempts",
        "timeout_seconds",
        "timeout",
        "expected_seconds",
        "duration_seconds",
        "duration_tolerance",
        "pass_score",
        "temperature",
    }
)
_SAFE_CHECK_PARAM_BOOLS = frozenset({"expect_audio"})
_SAFE_CHECK_PARAM_STRINGS = {"audio": frozenset({"required", "forbidden", "any"})}
_SAFE_CHECK_PARAM_LISTS = {"formats": frozenset({"png", "jpeg"})}


def _is_finite_number(value: object) -> TypeGuard[int | float]:
    """Return whether a value is a finite int or float, excluding bools."""
    return (
        not isinstance(value, bool)
        and isinstance(value, int | float)
        and math.isfinite(float(value))
    )


def _safe_check_params(params: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only typed, non-text check parameters safe for display.

    Free-form strings and nested mappings may hold prompt bodies or rules,
    so only allowlisted scalar parameters with validated types are exposed.
    """
    safe: dict[str, Any] = {}
    for key, value in params.items():
        name = str(key).strip()
        if name in _SAFE_CHECK_PARAM_BOOLS and isinstance(value, bool):
            safe[name] = value
        elif name in _SAFE_CHECK_PARAM_STRINGS and isinstance(value, str):
            if value in _SAFE_CHECK_PARAM_STRINGS[name]:
                safe[name] = value
        elif name in _SAFE_CHECK_PARAM_LISTS and isinstance(value, list | tuple):
            allowed = _SAFE_CHECK_PARAM_LISTS[name]
            if value and all(isinstance(item, str) and item in allowed for item in value):
                safe[name] = list(dict.fromkeys(value))
        elif name in _SAFE_CHECK_PARAM_NUMBERS and _is_finite_number(value):
            safe[name] = value
    return safe


def _float_mapping(raw: object) -> dict[str, float]:
    """Keep only finite numeric mappings such as thresholds."""
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(key): float(value)
        for key, value in raw.items()
        if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
    }


def _int_mapping(raw: object) -> dict[str, int]:
    """Keep only finite integer mappings such as floors."""
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(key): int(value)
        for key, value in raw.items()
        if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
    }


def _recipe_check_rules(check: ProfileCheck) -> tuple[str, ...]:
    """Explain why a recipe check rejects an item without exposing its prompts."""
    canonical = _CONTRACT_CHECK_ALIASES.get(check.id, check.id)
    try:
        contract = production.metadata.check_contract(canonical, with_context=False)
    except ProfileError:
        contract = None
    if contract is not None and contract.rules:
        return tuple(str(rule) for rule in contract.rules)
    rules: list[str] = []
    if check.description:
        rules.append(check.description)
    if check.criteria:
        rules.append("критерии: " + ", ".join(check.criteria))
    if check.thresholds:
        rules.append(
            "пороги: "
            + ", ".join(f"{key} ≥ {value:g}" for key, value in sorted(check.thresholds.items()))
        )
    if check.floors:
        rules.append(
            "минимумы: "
            + ", ".join(f"{key} ≥ {value}" for key, value in sorted(check.floors.items()))
        )
    if check.pass_score is not None:
        rules.append(f"проходной балл ≥ {check.pass_score}")
    if not rules:
        rules.append(
            f"отказ проверки {check.name or check.id} ({check.kind}, стадия {check.stage})"
        )
    return tuple(rules)


def _recipe_check_view(check: ProfileCheck) -> ProfileRecipeCheck:
    """Project one validated check into the read-only recipe DTO."""
    name = check.name or check.id
    return ProfileRecipeCheck(
        id=check.id,
        name=name,
        kind=check.kind,
        stage=check.stage,
        enabled=check.enabled,
        description=check.description,
        params=_safe_check_params(check.params),
        thresholds=dict(check.thresholds),
        floors=dict(check.floors),
        pass_score=check.pass_score,
        artifact=check.artifact,
        model=check.model,
        reasoning_effort=check.reasoning_effort,
        frames=check.param_frames,
        attempts=check.param_attempts,
        timeout_seconds=check.param_timeout,
        criteria=tuple(check.criteria),
        rules=_recipe_check_rules(check),
    )


def _stored_check(record: Any) -> ProfileCheck:
    """Convert one stored check row into the validated check descriptor shape."""
    return ProfileCheck(
        id=str(record.check_id),
        kind=str(record.kind),
        enabled=bool(record.enabled),
        stage=str(record.stage),
        params=dict(record.params or {}),
        artifact=record.artifact,
        thresholds=dict(record.thresholds or {}),
        prompt=record.prompt,
        questions=dict(record.questions or {}),
        rubric=record.rubric,
        criteria=tuple(record.criteria or ()),
        criteria_prompts=dict(record.criteria_prompts or {}),
        floors=dict(record.floors or {}),
        pass_score=record.pass_score,
        model=record.model,
        reasoning_effort=record.reasoning_effort,
        frames=record.frames,
        attempts=record.attempts,
        timeout_seconds=record.timeout_seconds,
        name=record.name,
        description=record.description,
    )


def _local_check_rules(kind: str, block: Mapping[str, Any]) -> list[str]:
    """Explain refusal reasons of a local image/video check step."""
    rules: list[str] = []
    width = block.get("width")
    height = block.get("height")
    min_bytes = block.get("min_bytes")
    if kind == "image":
        formats = block.get("formats", ["png", "jpeg"])
        if isinstance(formats, list | tuple):
            names = ", ".join(str(item) for item in formats)
            rules.append(f"формат изображения не входит в {names}")
        if isinstance(min_bytes, int) and not isinstance(min_bytes, bool) and min_bytes > 0:
            rules.append(f"файл меньше {min_bytes} байт")
        if isinstance(width, int) and not isinstance(width, bool):
            rules.append(f"ширина изображения не совпадает с {width}")
        if isinstance(height, int) and not isinstance(height, bool):
            rules.append(f"высота изображения не совпадает с {height}")
        return rules
    rules.append("в файле нет видеопотока")
    if isinstance(min_bytes, int) and not isinstance(min_bytes, bool) and min_bytes > 0:
        rules.append(f"файл меньше {min_bytes} байт")
    if isinstance(width, int) and not isinstance(width, bool):
        rules.append(f"ширина видео не совпадает с {width}")
    if isinstance(height, int) and not isinstance(height, bool):
        rules.append(f"высота видео не совпадает с {height}")
    audio = block.get("audio", "any")
    if audio == "required":
        rules.append("в видео нет аудиодорожки")
    elif audio == "forbidden":
        rules.append("аудиодорожка запрещена конфигом")
    duration = block.get("duration_seconds")
    if _is_finite_number(duration):
        rules.append(f"длительность видео вне допуска около {duration} с")
    return rules


def _local_step_check(step_id: str, config: Mapping[str, Any]) -> ProfileRecipeCheck | None:
    """Build a deterministic check view from a ``cube: check`` step config."""
    kind = config.get("kind")
    if kind not in {"image", "video"}:
        return None
    block = config.get(kind)
    if not isinstance(block, Mapping):
        return None
    return ProfileRecipeCheck(
        id=step_id,
        name=step_id,
        kind="deterministic",
        stage="final",
        enabled=True,
        description=f"Проверка {kind}",
        params=_safe_check_params(block),
        thresholds={},
        floors={},
        pass_score=None,
        artifact=None,
        model=None,
        reasoning_effort=None,
        frames=None,
        attempts=None,
        timeout_seconds=None,
        criteria=(),
        rules=tuple(_local_check_rules(kind, block)),
    )


def _judge_criteria(config: Mapping[str, Any]) -> tuple[str, ...]:
    """Return safe criterion names without question or prompt texts."""
    raw = config.get("criteria")
    if not isinstance(raw, list | tuple):
        return ()
    return tuple(item for item in raw if isinstance(item, str) and item.strip())


def _judge_verdict(
    config: Mapping[str, Any],
) -> tuple[dict[str, float], dict[str, int], int | None, dict[str, float]]:
    """Merge thresholds, floors, pass score and verdict scale maxima."""
    thresholds = _float_mapping(config.get("thresholds"))
    floors = _int_mapping(config.get("floors"))
    raw_pass = config.get("pass_score")
    pass_score: int | None = int(raw_pass) if _is_finite_number(raw_pass) else None
    scales: dict[str, float] = {}
    verdict = config.get("verdict")
    if not isinstance(verdict, Mapping):
        return thresholds, floors, pass_score, scales
    scores = verdict.get("scores")
    if isinstance(scores, Mapping):
        for key, spec in scores.items():
            if not isinstance(spec, Mapping):
                continue
            maximum = spec.get("max")
            floor = spec.get("floor")
            if _is_finite_number(maximum):
                scales[str(key)] = float(maximum)
            if _is_finite_number(floor):
                floors[str(key)] = int(floor)
    verdict_pass = verdict.get("pass_score")
    if _is_finite_number(verdict_pass):
        pass_score = int(verdict_pass)
    return thresholds, floors, pass_score, scales


def _judge_rules(
    step_id: str,
    *,
    thresholds: Mapping[str, float],
    floors: Mapping[str, int],
    pass_score: int | None,
    criteria: tuple[str, ...],
    scales: Mapping[str, float],
) -> tuple[str, ...]:
    """Explain refusal reasons without prompt texts or question bodies."""
    rules: list[str] = []
    if scales:
        rules.append(
            "шкала: " + ", ".join(f"{key} 0..{value:g}" for key, value in sorted(scales.items()))
        )
    if thresholds:
        rules.append(
            "пороги: "
            + ", ".join(f"{key} ≥ {value:g}" for key, value in sorted(thresholds.items()))
        )
    if floors:
        rules.append(
            "минимумы: " + ", ".join(f"{key} ≥ {value}" for key, value in sorted(floors.items()))
        )
    if pass_score is not None:
        rules.append(f"проходной балл ≥ {pass_score}")
    if criteria:
        rules.append("критерии: " + ", ".join(criteria))
    if not rules:
        rules.append(f"отказ проверки {step_id}")
    return tuple(rules)


def _judge_step_check(
    step_id: str,
    config: Mapping[str, Any],
    *,
    kind: str,
) -> ProfileRecipeCheck:
    """Build a safe LLM/Clef check view without prompts, rubrics or questions."""
    model = config.get("model")
    model_name = model.strip() if isinstance(model, str) and model.strip() else None
    thresholds, floors, pass_score, scales = _judge_verdict(config)
    criteria = _judge_criteria(config)
    params = _safe_check_params(config)
    for key, maximum in scales.items():
        params[f"{key}_max"] = maximum
    effort = config.get("reasoning_effort")
    frames = config.get("frames")
    attempts = config.get("attempts")
    timeout = config.get("timeout_seconds", config.get("timeout"))
    return ProfileRecipeCheck(
        id=step_id,
        name=step_id,
        kind=kind,
        stage="text",
        enabled=True,
        description="Проверка Clef" if kind == "clef" else "Проверка LLM-судьи",
        params=params,
        thresholds=thresholds,
        floors=floors,
        pass_score=pass_score,
        artifact=None,
        model=model_name,
        reasoning_effort=effort if isinstance(effort, str) else None,
        frames=frames if isinstance(frames, int) and not isinstance(frames, bool) else None,
        attempts=attempts if isinstance(attempts, int) and not isinstance(attempts, bool) else None,
        timeout_seconds=timeout if _is_finite_number(timeout) else None,
        criteria=criteria,
        rules=_judge_rules(
            step_id,
            thresholds=thresholds,
            floors=floors,
            pass_score=pass_score,
            criteria=criteria,
            scales=scales,
        ),
    )


def _step_check(step: Any) -> ProfileRecipeCheck | None:
    """Return the read-only check view of one recipe step when it checks."""
    cube = str(getattr(step, "cube", ""))
    config = getattr(step, "config", None)
    if not isinstance(config, Mapping):
        return None
    step_id = str(getattr(step, "id", ""))
    if cube == "check":
        return _local_step_check(step_id, config)
    if cube == "clef":
        return _judge_step_check(step_id, config, kind="clef")
    if cube == "llm" and (
        config.get("role") == "judge" or isinstance(config.get("verdict"), Mapping)
    ):
        return _judge_step_check(step_id, config, kind="llm")
    return None


def _step_checks(variants: Sequence[Any]) -> tuple[ProfileRecipeCheck, ...]:
    """Collect check declarations from recipe steps in deterministic order."""
    checks: list[ProfileRecipeCheck] = []
    seen: set[str] = set()
    for variant in variants:
        for step in getattr(variant, "steps", ()) or ():
            check = _step_check(step)
            if check is None or check.id in seen:
                continue
            seen.add(check.id)
            checks.append(check)
    return tuple(checks)


def _merge_checks(
    step_checks: Sequence[ProfileRecipeCheck],
    declared: Sequence[ProfileCheck],
    stored: Sequence[ProfileCheck],
) -> tuple[ProfileRecipeCheck, ...]:
    """Merge step, YAML and stored checks, preferring earlier declarations."""
    checks: list[ProfileRecipeCheck] = []
    seen: set[str] = set()
    for step_check in step_checks:
        if step_check.id not in seen:
            seen.add(step_check.id)
            checks.append(step_check)
    for declared_check in (*declared, *stored):
        if declared_check.id in seen:
            continue
        seen.add(declared_check.id)
        checks.append(_recipe_check_view(declared_check))
    return tuple(checks)


def recipe_view(
    info: ProfileInfo,
    loaded: Any,
    *,
    data_dir: Path,
) -> ProfileRecipe | None:
    """Build the read-only variant plan, checks and safe metadata of a recipe."""
    variants = tuple(getattr(loaded, "variants", ()) or ())
    if not variants:
        return None
    plans = plan_variants(variants)
    variant_views = tuple(
        ProfileRecipeVariant(
            id=plan.variant_id,
            type=plan.type,
            steps=tuple(
                ProfileRecipeStep(id=step.id, cube=step.cube, work_type=step.work_type)
                for step in plan.steps
            ),
        )
        for plan in plans
    )
    raw = _read_yaml(info.dir / "profile.yaml")
    declared = read_profile_checks(raw, info.id, directory=info.dir)
    stored = tuple(
        _stored_check(record) for record in load_profile_checks(data_dir, info.public_id)
    )
    checks = _merge_checks(_step_checks(variants), declared, stored)
    return ProfileRecipe(variants=variant_views, checks=checks)


__all__ = ["recipe_view"]
