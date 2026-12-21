"""Public DTOs of a cube recipe and its dry-run plan."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.cubes.contract import WorkType


@dataclass(frozen=True, slots=True)
class RecipeStep:
    """One cube step of a recipe variant in declaration order."""

    id: str
    cube: str
    inputs: Mapping[str, Any] = field(default_factory=dict)
    config: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RecipeVariant:
    """One named content variant with its declared cube steps."""

    id: str
    type: ContentType
    steps: tuple[RecipeStep, ...]


@dataclass(frozen=True, slots=True)
class PlannedStep:
    """One validated cube step with the work type of its passport."""

    id: str
    cube: str
    work_type: WorkType
    inputs: Mapping[str, Any] = field(default_factory=dict)
    config: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RecipePlan:
    """Ordered dry-run plan of one recipe variant."""

    variant_id: str
    type: ContentType
    steps: tuple[PlannedStep, ...]


__all__ = [
    "PlannedStep",
    "RecipePlan",
    "RecipeStep",
    "RecipeVariant",
]
