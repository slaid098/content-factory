"""Discovery of recipe step ids and cube work types of a profile."""

from __future__ import annotations

from typing import Any

import yaml

from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.cubes.contract import WorkType
from content_factory.schemas.cubes.recipe import RecipeVariant
from content_factory.schemas.profiles.registry import ProfileInfo
from content_factory.schemas.steps.catalog import (
    RecipeStepBinding,
    RecipeStepEntry,
)
from content_factory.schemas.steps.settings import require_step_id
from content_factory.schemas.suppliers.registry import SupplierInfo
from content_factory.services.cubes import plan_variants, read_variants

_PROFILE_FILENAME = "profile.yaml"


def read_profile_data(profile: ProfileInfo) -> dict[str, Any]:
    """Read ``profile.yaml`` of *profile* as a mapping.

    Raises:
        ProfileError: The file is missing, unreadable, invalid YAML or not a
            mapping.
    """
    path = profile.dir / _PROFILE_FILENAME
    try:
        payload: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as ex:
        raise ProfileError(f"не удалось прочитать {path}: файл не в UTF-8") from ex
    except OSError as ex:
        raise ProfileError(f"не удалось прочитать {path}: {ex}") from ex
    except yaml.YAMLError as ex:
        raise ProfileError(f"не удалось разобрать {path}: {ex}") from ex
    if not isinstance(payload, dict):
        raise ProfileError(f"profile.yaml должен быть словарём: {path}")
    return payload


def profile_variants(
    profile: ProfileInfo,
    *,
    cubes: Any = None,
) -> tuple[RecipeVariant, ...]:
    """Return validated recipe variants of *profile* or empty for legacy."""
    data = read_profile_data(profile)
    return read_variants(data, profile.dir, cubes=cubes)


def bindings_for_variants(
    variants: tuple[RecipeVariant, ...],
    *,
    cubes: Any = None,
) -> tuple[RecipeStepBinding, ...]:
    """Build the ordered union of recipe step ids across *variants*."""
    if not variants:
        return ()
    plans = plan_variants(variants, cubes=cubes)
    order: list[str] = []
    work_types: dict[str, WorkType] = {}
    entries: dict[str, list[RecipeStepEntry]] = {}
    for variant, plan in zip(variants, plans, strict=True):
        for step, planned in zip(variant.steps, plan.steps, strict=True):
            try:
                step_id = require_step_id(step.id)
            except ValueError as ex:
                raise ProfileError(f"недопустимый id шага рецепта: {ex}") from ex
            if step_id not in entries:
                order.append(step_id)
                work_types[step_id] = planned.work_type
                entries[step_id] = []
            entries[step_id].append(RecipeStepEntry(variant=variant, step=step))
    return tuple(
        RecipeStepBinding(
            id=step_id,
            work_type=work_types[step_id],
            entries=tuple(entries[step_id]),
        )
        for step_id in order
    )


def profile_step_bindings(
    profile: ProfileInfo,
    *,
    cubes: Any = None,
) -> tuple[RecipeStepBinding, ...]:
    """Return recipe steps of *profile*; empty for a legacy profile."""
    variants = profile_variants(profile, cubes=cubes)
    return bindings_for_variants(variants, cubes=cubes)


def find_binding(
    bindings: tuple[RecipeStepBinding, ...],
    step_id: str,
) -> RecipeStepBinding | None:
    """Return the binding with *step_id* or ``None``."""
    for binding in bindings:
        if binding.id == step_id:
            return binding
    return None


def supplier_step_bindings(
    supplier: SupplierInfo,
    *,
    cubes: Any = None,
) -> tuple[RecipeStepBinding, ...]:
    """Return the ordered step bindings across every variant of *supplier*.

    Raises:
        SupplierError: A variant recipe step fails validation.
    """
    variants = tuple(supplier.variants.values())
    try:
        return bindings_for_variants(variants, cubes=cubes)
    except ProfileError as ex:
        raise SupplierError(f"поставщик {supplier.id}: неверный рецепт: {ex}") from ex


def find_supplier_binding(
    supplier: SupplierInfo,
    step_id: str,
    *,
    cubes: Any = None,
) -> RecipeStepBinding | None:
    """Return the binding with *step_id* in *supplier* or ``None``."""
    return find_binding(supplier_step_bindings(supplier, cubes=cubes), step_id)


__all__ = [
    "bindings_for_variants",
    "find_binding",
    "find_supplier_binding",
    "profile_step_bindings",
    "profile_variants",
    "read_profile_data",
    "supplier_step_bindings",
]
