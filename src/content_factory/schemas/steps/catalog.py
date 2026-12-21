"""Recipe step bindings and resolved production step targets."""

from __future__ import annotations

from dataclasses import dataclass

from content_factory.schemas.cubes.contract import WorkType
from content_factory.schemas.cubes.recipe import RecipeStep, RecipeVariant
from content_factory.schemas.profiles.registry import ProfileInfo
from content_factory.schemas.steps.settings import StepName


@dataclass(frozen=True, slots=True)
class RecipeStepEntry:
    """One variant that declares a recipe step."""

    variant: RecipeVariant
    step: RecipeStep


@dataclass(frozen=True, slots=True)
class RecipeStepBinding:
    """Recipe step id with every variant occurrence in declaration order."""

    id: str
    work_type: WorkType
    entries: tuple[RecipeStepEntry, ...]


@dataclass(frozen=True, slots=True)
class StepTarget:
    """Resolved profile step with the work type of a recipe cube."""

    profile: ProfileInfo
    step: str | StepName
    work_type: WorkType | None
    recipe: bool = False


__all__ = ["RecipeStepBinding", "RecipeStepEntry", "StepTarget"]
