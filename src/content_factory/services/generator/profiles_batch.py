"""Batch loading of generator profiles."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.profiles.registry import PipelineBlock
from content_factory.services.generator.profiles import _Profile, load_profile, parse_names
from content_factory.services.production import filter_recipe


def load_generation_profiles(
    profiles: str,
    root: Path,
    selected: ContentType | None,
) -> list[_Profile]:
    """Load the requested profiles for a generation batch.

    Every profile must declare the generation block. With *selected*, only
    the recipe layers of that content type are kept.

    Args:
        profiles: Comma-separated profile names.
        root: Directory of all profiles.
        selected: Content type to keep, or ``None`` for every layer.

    Returns:
        Loaded profiles in request order.

    Raises:
        ProfileError: No name is given, a profile is malformed or lacks the
            generation block, or a filtered layer has a dropped input.
    """
    loaded = [load_profile(name, root) for name in parse_names(profiles)]
    for profile in loaded:
        if PipelineBlock.GENERATION not in profile.pipeline:
            raise ProfileError(
                f"профиль {profile.name} не в generation-полосе: в pipeline нет блока generation"
            )
    if selected is None:
        return loaded
    return [
        replace(
            profile,
            production=filter_recipe(profile.name, profile.production, selected),
        )
        for profile in loaded
    ]


__all__ = ["load_generation_profiles"]
