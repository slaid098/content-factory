"""Validated production recipe of one profile."""

from __future__ import annotations

from dataclasses import dataclass

from content_factory.schemas.generator.pipeline import Layer
from content_factory.schemas.profiles.registry import ProductionMethod, ProfileType


@dataclass(frozen=True, slots=True)
class ProfileRecipe:
    """Validated production recipe together with the profile identity."""

    layers: tuple[Layer, ...]
    profile_type: ProfileType
    method: ProductionMethod


__all__ = ["ProfileRecipe"]
