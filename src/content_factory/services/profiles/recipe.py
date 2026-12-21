"""Read-only recipe and check views of generator profiles."""

from __future__ import annotations

import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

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
        "frames",
        "attempts",
        "timeout_seconds",
        "timeout",
        "expected_seconds",
        "pass_score",
    }
)
_SAFE_CHECK_PARAM_BOOLS = frozenset({"expect_audio", "audio"})


def _safe_check_params(params: Mapping[str, object]) -> dict[str, Any]:
    """Keep only typed, non-text check parameters safe for display.

    Free-form strings and nested mappings may hold prompt bodies or rules,
    so only allowlisted scalar parameters with validated types are exposed.
    """
    safe: dict[str, Any] = {}
    for key, value in params.items():
        name = str(key).strip()
        if name in _SAFE_CHECK_PARAM_BOOLS and isinstance(value, bool):
            safe[name] = value
            continue
        if (
            name in _SAFE_CHECK_PARAM_NUMBERS
            and not isinstance(value, bool)
            and isinstance(value, int | float)
            and math.isfinite(float(value))
        ):
            safe[name] = value
    return safe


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


def recipe_view(
    info: ProfileInfo,
    loaded: Any,
    *,
    data_dir: Path,
) -> ProfileRecipe | None:
    """Build the read-only variant plan and checks of a recipe profile.

    Returns ``None`` for legacy profiles, whose ``production`` layers stay
    unchanged. Recipe profiles expose the ordered dry-run plan and safe check
    metadata from the profile YAML and stored check rows, without prompt texts.
    """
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
    checks: list[ProfileRecipeCheck] = []
    seen: set[str] = set()
    for check in (*declared, *stored):
        if check.id in seen:
            continue
        seen.add(check.id)
        checks.append(_recipe_check_view(check))
    return ProfileRecipe(variants=variant_views, checks=tuple(checks))


__all__ = ["recipe_view"]
