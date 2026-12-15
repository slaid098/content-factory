"""Prompt API bodies of a profile: template, cards and photo text.

The file primitives live in :mod:`content_factory.utils.prompts` because the
generator uses them too. This module adds the profile API view: load the
validated profile, build every card prompt and store the overrides.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

from content_factory.constants import PROFILES_DIR
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.api import (
    ProfilePrompts,
    PromptCard,
    PromptCardResponse,
    PromptFile,
)
from content_factory.schemas.profiles.registry import PipelineBlock, ProductionMethod
from content_factory.services.generator import load_profile, load_uniq_profile, profile_identity
from content_factory.services.profiles.registry import get_profile
from content_factory.utils.prompts import (
    TEXT_PROMPT_FILENAME,
    card_prompt,
    read_look_overrides,
    read_template_file,
    read_text_prompt_file,
    template_path,
    validate_prompt_text,
    write_look_overrides,
    write_text_file,
)


class _PromptLook(Protocol):
    """Card fields prompt rendering reads."""

    @property
    def id(self) -> str:
        """Card id used by an override."""
        ...

    @property
    def values(self) -> Mapping[str, object]:
        """Appearance values of the card."""
        ...

    @property
    def prompt(self) -> str | None:
        """Override text, or ``None`` when the card uses the template."""
        ...


class _PromptProfile(Protocol):
    """Profile fields prompt rendering and the prompt view read."""

    @property
    def name(self) -> str:
        """Profile name for error messages."""
        ...

    @property
    def dir(self) -> Path:
        """Profile directory that holds the prompt files."""
        ...

    @property
    def looks(self) -> tuple[_PromptLook, ...]:
        """Appearance cards in ``looks.yaml`` order."""
        ...

    @property
    def pipeline(self) -> tuple[PipelineBlock, ...]:
        """Declared pipeline blocks of the profile."""
        ...


def read_profile_prompts(data_dir: Path, profile_id: str) -> ProfilePrompts:
    """Build the prompt view of one profile.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.

    Returns:
        The used template, every card with its stable prompt and the text
        prompt when the pipeline has a ``text`` block.

    Raises:
        ProfileError: The profile is missing or malformed.
    """
    profile = _load_profile(data_dir, profile_id)
    template = None
    try:
        filename, text = read_template_file(profile.dir)
    except ProfileError:
        if profile.looks:
            raise
    else:
        template = PromptFile(filename=filename, text=text)
    cards = tuple(
        PromptCard(
            id=look.id,
            values=dict(look.values),
            prompt=_card_prompt(profile, look),
            overridden=look.prompt is not None,
        )
        for look in profile.looks
    )
    photo = None
    if _has_text_block(profile.pipeline):
        name, text = read_text_prompt_file(profile.dir)
        photo = PromptFile(filename=name, text=text)
    return ProfilePrompts(template=template, cards=cards, photo=photo)


def write_prompt_template(data_dir: Path, profile_id: str, text: str) -> PromptFile:
    """Replace the scene template used by one profile.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        text: New template text.

    Returns:
        The written file name and text.

    Raises:
        ProfileError: The profile is missing, malformed or has no template.
        ProfileValidationError: The text is blank or too long.
        ProfileStorageError: The file cannot be written.
    """
    profile = _load_profile(data_dir, profile_id)
    validate_prompt_text(text)
    path = template_path(profile.dir)
    write_text_file(path, text)
    return PromptFile(filename=path.name, text=text)


def write_card_prompt(
    data_dir: Path,
    profile_id: str,
    look_id: str,
    text: str,
) -> PromptCardResponse:
    """Store or clear one card prompt override.

    An empty or whitespace-only text removes the override, so the prompt is
    built from the template again. A non-empty text is stored in
    ``look_overrides.yaml`` and wins over the template.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        look_id: Appearance card id from ``looks.yaml``.
        text: Override text or a blank value to clear it.

    Returns:
        The card id, the rebuilt prompt and whether an override is stored.

    Raises:
        ProfileError: The profile or the card is missing or malformed.
        ProfileValidationError: The text is too long.
        ProfileStorageError: The override file cannot be written.
    """
    profile = _load_profile(data_dir, profile_id)
    _find_look(profile, look_id)
    overrides = read_look_overrides(profile.dir)
    if text.strip():
        validate_prompt_text(text)
        overrides[look_id] = text
    else:
        overrides.pop(look_id, None)
    write_look_overrides(profile.dir, overrides)
    updated = _load_profile(data_dir, profile_id)
    updated_look = _find_look(updated, look_id)
    return PromptCardResponse(
        id=updated_look.id,
        prompt=_card_prompt(updated, updated_look),
        overridden=updated_look.prompt is not None,
    )


def write_text_prompt(data_dir: Path, profile_id: str, text: str) -> PromptFile:
    """Replace ``text_prompt.txt`` of a profile with a text block.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        text: New text prompt.

    Returns:
        The written file name and text.

    Raises:
        ProfileError: The profile is missing or malformed, or its pipeline
            has no text block.
        ProfileValidationError: The text is blank or too long.
        ProfileStorageError: The file cannot be written.
    """
    profile = _load_profile(data_dir, profile_id)
    if not _has_text_block(profile.pipeline):
        raise ProfileError(f"у профиля {profile_id} нет блока text")
    validate_prompt_text(text)
    path = profile.dir / TEXT_PROMPT_FILENAME
    write_text_file(path, text)
    return PromptFile(filename=path.name, text=text)


def _load_profile(data_dir: Path, profile_id: str) -> _PromptProfile:
    """Resolve a canonical or legacy id and load the profile of its method."""
    storage_id = get_profile(data_dir, profile_id).id
    root = data_dir / PROFILES_DIR
    identity = profile_identity(storage_id, root)
    if identity.method is ProductionMethod.UNIQUEIZATION:
        return load_uniq_profile(storage_id, root)
    return load_profile(storage_id, root)


def _card_prompt(profile: _PromptProfile, look: _PromptLook) -> str:
    """Build one card prompt with a fixed seed for a stable API view."""
    _, template = read_template_file(profile.dir)
    return card_prompt(template, look.values, look.prompt, random.Random(0))


def _find_look(profile: _PromptProfile, look_id: str) -> _PromptLook:
    """Return one card of a loaded profile."""
    for look in profile.looks:
        if look.id == look_id:
            return look
    raise ProfileError(f"у профиля {profile.name} нет карточки {look_id!r}")


def _has_text_block(pipeline: Sequence[PipelineBlock]) -> bool:
    """Return whether the pipeline declares the text block."""
    return PipelineBlock.TEXT in pipeline


__all__ = [
    "read_profile_prompts",
    "write_card_prompt",
    "write_prompt_template",
    "write_text_prompt",
]
