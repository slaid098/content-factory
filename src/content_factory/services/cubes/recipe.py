"""Loading, validation and dry-run planning of ``recipe.variants``."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from content_factory.exceptions.cubes import CubeError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.cubes.contract import CubePassport, WorkType
from content_factory.schemas.cubes.recipe import PlannedStep, RecipePlan, RecipeStep, RecipeVariant
from content_factory.services.cubes.registry import CubeRegistry, default_registry

_SAFE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
_VARIANT_KEYS = frozenset({"type", "steps"})
_STEP_KEYS = frozenset({"id", "cube", "inputs", "config"})
_STEP_MARKER_KEYS = frozenset({"$step", "output"})
_CONTENT_TYPES = frozenset({"photo", "video"})


@dataclass(frozen=True, slots=True)
class _RawStep:
    """One structurally checked step before markers are resolved."""

    id: str
    cube: str
    inputs: Mapping[str, Any]
    config: Mapping[str, Any]
    index: int


@dataclass(frozen=True, slots=True)
class _RawVariant:
    """One structurally checked variant before cube lookup and resolution."""

    id: str
    type: ContentType
    steps: tuple[_RawStep, ...]
    step_ids: frozenset[str]


def read_variants(
    data: Mapping[str, Any],
    profile_dir: Path,
    *,
    cubes: CubeRegistry | None = None,
) -> tuple[RecipeVariant, ...]:
    """Read and validate ``recipe.variants`` of one profile.

    The loader never runs a cube: it only resolves passports to check cube
    names and per-step work types. ``$file`` markers are replaced by JSON
    files inside *profile_dir*, and ``$step`` markers in step inputs must
    point to an earlier step of the same variant.

    Args:
        data: Parsed ``profile.yaml``.
        profile_dir: Directory of the profile, the root for ``$file`` paths.
        cubes: Cube registry to consult; the process registry when omitted.

    Returns:
        Validated variants in declaration order with steps in YAML order, or
        an empty tuple when ``recipe.variants`` is absent.

    Raises:
        ProfileError: The recipe block, a variant, a step, a cube reference,
            a ``$file`` marker or a ``$step`` marker violates the contract.
    """
    if "recipe" not in data:
        return ()
    raw_recipe = data["recipe"]
    if not isinstance(raw_recipe, Mapping):
        raise ProfileError("recipe в профиле должен быть словарём")
    if "variants" not in raw_recipe:
        return ()
    raw_variants = raw_recipe["variants"]
    if not isinstance(raw_variants, Mapping) or not raw_variants:
        raise ProfileError("recipe.variants должен быть непустым словарём")
    if "production" in data:
        raise ProfileError("в профиле нельзя одновременно задавать production и recipe.variants")

    raw = _read_raw_variants(raw_variants)
    root = profile_dir.resolve()
    registry = cubes if cubes is not None else default_registry()
    all_ids = {variant.id: variant.step_ids for variant in raw}
    passports: dict[str, CubePassport] = {}
    step_work_types: dict[str, WorkType] = {}
    variants: list[RecipeVariant] = []
    for variant in raw:
        prior: set[str] = set()
        steps: list[RecipeStep] = []
        for step in variant.steps:
            label = f"шаг {step.index} ({step.id!r}) варианта {variant.id!r}"
            passport = _passport(registry, step.cube, label, passports)
            previous = step_work_types.get(step.id)
            if previous is not None and previous != passport.work_type:
                raise ProfileError(
                    f"{label}: work_type кубика {passport.work_type.value!r} "
                    f"не совпадает с work_type {previous.value!r} шага с тем же id "
                    "в другом варианте"
                )
            step_work_types[step.id] = passport.work_type
            inputs = _resolve_node(
                step.inputs,
                label=label,
                profile_dir=profile_dir,
                root=root,
                allow_step=True,
                prior_ids=prior,
                step_id=step.id,
                variant_id=variant.id,
                all_ids=all_ids,
                stack=(),
            )
            config = _resolve_node(
                step.config,
                label=label,
                profile_dir=profile_dir,
                root=root,
                allow_step=False,
                prior_ids=prior,
                step_id=step.id,
                variant_id=variant.id,
                all_ids=all_ids,
                stack=(),
            )
            if not isinstance(inputs, Mapping) or not isinstance(config, Mapping):
                raise ProfileError(f"{label}: inputs и config должны остаться словарями")
            steps.append(
                RecipeStep(
                    id=step.id,
                    cube=step.cube,
                    inputs=dict(inputs),
                    config=dict(config),
                )
            )
            prior.add(step.id)
        variants.append(RecipeVariant(id=variant.id, type=variant.type, steps=tuple(steps)))
    return tuple(variants)


def plan_variants(
    variants: Sequence[RecipeVariant],
    *,
    cubes: CubeRegistry | None = None,
) -> tuple[RecipePlan, ...]:
    """Build the ordered dry-run plan of *variants* without running cubes.

    Args:
        variants: Validated recipe variants in declaration order.
        cubes: Cube registry to consult; the process registry when omitted.

    Returns:
        One plan per variant with the passport work type of every step.

    Raises:
        ProfileError: A step names an unknown cube.
    """
    registry = cubes if cubes is not None else default_registry()
    passports: dict[str, CubePassport] = {}
    work_types: dict[str, WorkType] = {}
    plans: list[RecipePlan] = []
    for variant in variants:
        planned: list[PlannedStep] = []
        for step in variant.steps:
            label = f"шаг {step.id!r} варианта {variant.id!r}"
            passport = _passport(registry, step.cube, label, passports)
            previous = work_types.get(step.id)
            if previous is not None and previous != passport.work_type:
                raise ProfileError(
                    f"{label}: work_type {passport.work_type.value!r} не совпадает с "
                    f"work_type {previous.value!r} шага с тем же id в другом варианте"
                )
            work_types[step.id] = passport.work_type
            planned.append(
                PlannedStep(
                    id=step.id,
                    cube=step.cube,
                    work_type=passport.work_type,
                    inputs=step.inputs,
                    config=step.config,
                )
            )
        plans.append(RecipePlan(variant_id=variant.id, type=variant.type, steps=tuple(planned)))
    return tuple(plans)


def dry_run_recipe(
    variants: Sequence[RecipeVariant],
    *,
    cubes: CubeRegistry | None = None,
) -> tuple[RecipePlan, ...]:
    """Alias of :func:`plan_variants` for callers of the dry-run plan."""
    return plan_variants(variants, cubes=cubes)


def _read_raw_variants(raw_variants: Mapping[Any, Any]) -> tuple[_RawVariant, ...]:
    """Check the structure and ids of every variant before marker resolution."""
    variants: list[_RawVariant] = []
    for variant_key, raw_variant in raw_variants.items():
        if not isinstance(variant_key, str) or _SAFE_NAME_RE.fullmatch(variant_key) is None:
            raise ProfileError(
                f"вариант {variant_key!r}: недопустимый id, допустимы [a-z0-9][a-z0-9_-]*"
            )
        variant_id = variant_key
        if not isinstance(raw_variant, Mapping):
            raise ProfileError(f"вариант {variant_id!r}: должен быть словарём")
        extra_variant = sorted(str(key) for key in raw_variant if key not in _VARIANT_KEYS)
        if extra_variant:
            raise ProfileError(f"вариант {variant_id!r}: лишние ключи {', '.join(extra_variant)}")
        if "type" not in raw_variant:
            raise ProfileError(f"вариант {variant_id!r}: нет ключа type")
        raw_type = raw_variant["type"]
        if not isinstance(raw_type, str) or raw_type not in _CONTENT_TYPES:
            raise ProfileError(
                f"вариант {variant_id!r}: type должен быть photo или video, получено {raw_type!r}"
            )
        content_type = ContentType(raw_type)
        if "steps" not in raw_variant:
            raise ProfileError(f"вариант {variant_id!r}: нет ключа steps")
        raw_steps = raw_variant["steps"]
        if not isinstance(raw_steps, list) or not raw_steps:
            raise ProfileError(f"вариант {variant_id!r}: steps должен быть непустым списком")
        steps: list[_RawStep] = []
        seen: set[str] = set()
        for index, raw_step in enumerate(raw_steps, start=1):
            step = _read_raw_step(raw_step, index, variant_id)
            if step.id in seen:
                raise ProfileError(f"вариант {variant_id!r}: повтор id шага {step.id!r}")
            seen.add(step.id)
            steps.append(step)
        variants.append(
            _RawVariant(
                id=variant_id,
                type=content_type,
                steps=tuple(steps),
                step_ids=frozenset(seen),
            )
        )
    return tuple(variants)


def _read_raw_step(raw_step: object, index: int, variant_id: str) -> _RawStep:
    """Validate one step mapping and its safe id and cube name."""
    if not isinstance(raw_step, Mapping):
        raise ProfileError(f"шаг {index} варианта {variant_id!r} должен быть словарём")
    extra = sorted(str(key) for key in raw_step if key not in _STEP_KEYS)
    if extra:
        raise ProfileError(f"шаг {index} варианта {variant_id!r}: лишние ключи {', '.join(extra)}")
    step_id = raw_step.get("id")
    if not isinstance(step_id, str) or _SAFE_NAME_RE.fullmatch(step_id) is None:
        raise ProfileError(f"шаг {index} варианта {variant_id!r}: недопустимый id {step_id!r}")
    cube = raw_step.get("cube")
    if not isinstance(cube, str) or _SAFE_NAME_RE.fullmatch(cube) is None:
        raise ProfileError(
            f"шаг {step_id!r} варианта {variant_id!r}: недопустимое имя кубика {cube!r}"
        )
    inputs = raw_step.get("inputs", {})
    if not isinstance(inputs, Mapping):
        raise ProfileError(f"шаг {step_id!r} варианта {variant_id!r}: inputs должен быть словарём")
    config = raw_step.get("config", {})
    if not isinstance(config, Mapping):
        raise ProfileError(f"шаг {step_id!r} варианта {variant_id!r}: config должен быть словарём")
    return _RawStep(id=step_id, cube=cube, inputs=inputs, config=config, index=index)


def _passport(
    registry: CubeRegistry,
    cube: str,
    label: str,
    cache: dict[str, CubePassport],
) -> CubePassport:
    """Resolve a cube from the registry and return its cached passport."""
    cached = cache.get(cube)
    if cached is not None:
        return cached
    try:
        instance = registry.resolve(cube)
        passport = instance.passport
    except CubeError as ex:
        raise ProfileError(f"{label}: неизвестный кубик {cube!r}: {ex}") from ex
    except Exception as ex:
        raise ProfileError(f"{label}: не удалось получить паспорт кубика {cube!r}: {ex}") from ex
    if not isinstance(passport, CubePassport):
        raise ProfileError(f"{label}: кубик {cube!r} вернул некорректный паспорт")
    cache[cube] = passport
    return passport


def _resolve_node(
    value: object,
    *,
    label: str,
    profile_dir: Path,
    root: Path,
    allow_step: bool,
    prior_ids: set[str],
    step_id: str,
    variant_id: str,
    all_ids: Mapping[str, frozenset[str]],
    stack: tuple[Path, ...],
) -> object:
    """Recursively resolve ``$file`` and validate ``$step`` markers."""
    if isinstance(value, Mapping):
        if "$file" in value:
            if set(value.keys()) != {"$file"}:
                raise ProfileError(f"{label}: маркер $file должен содержать ровно один ключ")
            return _resolve_file(
                value["$file"],
                label=label,
                profile_dir=profile_dir,
                root=root,
                allow_step=allow_step,
                prior_ids=prior_ids,
                step_id=step_id,
                variant_id=variant_id,
                all_ids=all_ids,
                stack=stack,
            )
        if "$step" in value:
            if not allow_step:
                raise ProfileError(f"{label}: $step допустим только в inputs, не в config")
            return _resolve_step(
                value,
                label=label,
                prior_ids=prior_ids,
                step_id=step_id,
                variant_id=variant_id,
                all_ids=all_ids,
            )
        return {
            key: _resolve_node(
                item,
                label=label,
                profile_dir=profile_dir,
                root=root,
                allow_step=allow_step,
                prior_ids=prior_ids,
                step_id=step_id,
                variant_id=variant_id,
                all_ids=all_ids,
                stack=stack,
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _resolve_node(
                item,
                label=label,
                profile_dir=profile_dir,
                root=root,
                allow_step=allow_step,
                prior_ids=prior_ids,
                step_id=step_id,
                variant_id=variant_id,
                all_ids=all_ids,
                stack=stack,
            )
            for item in value
        ]
    if isinstance(value, tuple):
        return tuple(
            _resolve_node(
                item,
                label=label,
                profile_dir=profile_dir,
                root=root,
                allow_step=allow_step,
                prior_ids=prior_ids,
                step_id=step_id,
                variant_id=variant_id,
                all_ids=all_ids,
                stack=stack,
            )
            for item in value
        )
    return value


def _resolve_file(
    raw_path: object,
    *,
    label: str,
    profile_dir: Path,
    root: Path,
    allow_step: bool,
    prior_ids: set[str],
    step_id: str,
    variant_id: str,
    all_ids: Mapping[str, frozenset[str]],
    stack: tuple[Path, ...],
) -> object:
    """Read a JSON ``$file`` inside the profile directory and resolve its markers."""
    if not isinstance(raw_path, str):
        raise ProfileError(f"{label}: $file должен быть строкой с относительным путём")
    if not raw_path.strip():
        raise ProfileError(f"{label}: $file не может быть пустым")
    relative = Path(raw_path)
    if relative.is_absolute():
        raise ProfileError(f"{label}: $file не может быть абсолютным путём: {raw_path!r}")
    if ".." in relative.parts:
        raise ProfileError(
            f"{label}: $file не может выходить из каталога профиля через '..': {raw_path!r}"
        )
    candidate = profile_dir / relative
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError) as ex:
        raise ProfileError(f"{label}: не удалось разрешить $file {raw_path!r}: {ex}") from ex
    if not resolved.is_relative_to(root):
        raise ProfileError(f"{label}: $file выходит за каталог профиля: {raw_path!r}")
    if not resolved.exists():
        raise ProfileError(f"{label}: файл $file не найден: {raw_path!r}")
    if not resolved.is_file():
        raise ProfileError(f"{label}: $file указывает на каталог или не файл: {raw_path!r}")
    if resolved in stack:
        raise ProfileError(f"{label}: цикл вложенных $file: {raw_path!r}")
    try:
        text = resolved.read_text(encoding="utf-8")
    except UnicodeDecodeError as ex:
        raise ProfileError(f"{label}: файл $file не в UTF-8: {raw_path!r}") from ex
    except OSError as ex:
        raise ProfileError(f"{label}: не удалось прочитать $file {raw_path!r}: {ex}") from ex
    try:
        payload: object = json.loads(text)
    except json.JSONDecodeError as ex:
        raise ProfileError(f"{label}: битый JSON в $file {raw_path!r}: {ex}") from ex
    return _resolve_node(
        payload,
        label=label,
        profile_dir=profile_dir,
        root=root,
        allow_step=allow_step,
        prior_ids=prior_ids,
        step_id=step_id,
        variant_id=variant_id,
        all_ids=all_ids,
        stack=(*stack, resolved),
    )


def _resolve_step(
    marker: Mapping[Any, Any],
    *,
    label: str,
    prior_ids: set[str],
    step_id: str,
    variant_id: str,
    all_ids: Mapping[str, frozenset[str]],
) -> dict[str, object]:
    """Validate a ``$step`` marker and keep it as a marker for runtime."""
    extra = sorted(str(key) for key in marker if key not in _STEP_MARKER_KEYS)
    if extra:
        raise ProfileError(f"{label}: лишние ключи в маркере $step: {', '.join(extra)}")
    reference = marker.get("$step")
    if not isinstance(reference, str) or _SAFE_NAME_RE.fullmatch(reference) is None:
        raise ProfileError(f"{label}: $step должен ссылаться на id шага: {reference!r}")
    if "output" in marker:
        output = marker["output"]
        if not isinstance(output, str) or not output.strip():
            raise ProfileError(f"{label}: $step.output должен быть непустой строкой")
    if reference == step_id:
        raise ProfileError(f"{label}: $step ссылается на сам шаг {reference!r}")
    if reference not in prior_ids:
        if reference in all_ids[variant_id]:
            raise ProfileError(
                f"{label}: $step {reference!r} ссылается на будущий шаг варианта {variant_id!r}"
            )
        if any(reference in ids for other, ids in all_ids.items() if other != variant_id):
            raise ProfileError(f"{label}: $step {reference!r} ссылается на шаг другого варианта")
        raise ProfileError(f"{label}: $step {reference!r} ссылается на неизвестный шаг")
    result: dict[str, object] = {"$step": reference}
    if "output" in marker:
        result["output"] = marker["output"]
    return result


__all__ = [
    "dry_run_recipe",
    "plan_variants",
    "read_variants",
]
