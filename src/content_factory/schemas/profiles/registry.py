"""One profile as the registry sees it: type, method and pipeline."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.profiles.delivery import DeliveryInfo

CANONICAL_PROFILE_RE = re.compile(r"profile_([1-9]\d*)")
"""Canonical flat profile id ``profile_<N>`` with a positive number."""


def is_canonical_profile_id(value: str) -> bool:
    """Return whether *value* is a canonical flat ``profile_<N>`` id."""
    return CANONICAL_PROFILE_RE.fullmatch(value) is not None


def allocate_canonical_id(used: Iterable[str], preferred_name: str | None = None) -> str:
    """Return the next free canonical ``profile_<N>`` id.

    The profile name is preferred when it is already a canonical id and is
    still free; otherwise the smallest positive free number is used.
    """
    taken = set(used)
    if (
        preferred_name is not None
        and is_canonical_profile_id(preferred_name)
        and preferred_name not in taken
    ):
        return preferred_name
    number = 1
    while f"profile_{number}" in taken:
        number += 1
    return f"profile_{number}"


class ProfileType(StrEnum):
    """What a profile produces."""

    SHORTS = "shorts"
    POSTS = "posts"


class ProductionMethod(StrEnum):
    """How a profile produces its content."""

    GENERATION = "generation"
    PROGRAMMATIC = "programmatic"
    UNIQUEIZATION = "uniqueization"


class PipelineBlock(StrEnum):
    """Production flow blocks a profile may declare."""

    GENERATION = "generation"
    UNIQ = "uniq"
    QC = "qc"
    TEXT = "text"
    ASSEMBLY = "assembly"


@dataclass(frozen=True, slots=True)
class ProfileIdentity:
    """The mandatory type, method and pipeline of one profile."""

    profile_type: ProfileType
    method: ProductionMethod
    pipeline: tuple[PipelineBlock, ...]


@dataclass(frozen=True, slots=True)
class ContentIdConfig:
    """Content ID thresholds of a uniqueization profile.

    Both thresholds are optional in the YAML contract, but a checked copy is
    accepted only when both are declared: without them the gate is
    fail-closed and only the explicit canary flag accepts a ``not_checked``
    copy.
    """

    max_similarity: float | None = None
    max_copy_similarity: float | None = None

    @property
    def configured(self) -> bool:
        """Return whether both similarity thresholds are declared."""
        return self.max_similarity is not None and self.max_copy_similarity is not None


@dataclass(frozen=True, slots=True)
class ThemeEntry:
    """One theme of the catalog."""

    code: str
    title: str


@dataclass(frozen=True, slots=True)
class LanguageEntry:
    """One language added to the system with its General stock target."""

    code: str
    title: str
    stock_target: int


@dataclass(frozen=True, slots=True)
class RegistryProfile:
    """One row of the profile registry, without YAML-backed fields."""

    profile_id: str
    name: str
    language: str
    theme: str
    profile_type: ProfileType
    method: ProductionMethod
    pipeline: tuple[PipelineBlock, ...]
    deliverable: bool
    canonical_id: str = ""
    multi_channel: bool = False

    @property
    def category(self) -> str:
        """Return the first segment of the profile id."""
        return self.profile_id.split("/", 1)[0]


@dataclass(frozen=True, slots=True)
class ProfileInfo:
    """Profile fields needed to plan production and count its stock.

    Identity, theme and language come from the database registry; the
    directory of ``profile.yaml`` supplies recipes, prompts and assets, and
    is always built as ``profiles/<profile_id>``. A profile has exactly one
    ``profile_type`` and one ``method``; its ``pipeline`` lists the flow
    blocks that may create work for it. ``niche`` keeps the public name of
    the theme field for the API contract.
    """

    id: str
    category: str
    name: str
    language: str
    niche: str
    dir: Path
    profile_type: ProfileType
    method: ProductionMethod
    pipeline: tuple[PipelineBlock, ...]
    delivery: DeliveryInfo = field(default_factory=DeliveryInfo)
    title: str | None = None
    summary: str | None = None
    width: int | None = None
    height: int | None = None
    audio: bool = True
    engine_profile: str | None = None
    content_id: ContentIdConfig = field(default_factory=ContentIdConfig)
    deliverable: bool = True
    multi_channel: bool = False
    language_title: str = ""
    canonical_id: str = ""
    recipe_outputs: tuple[ContentType, ...] = ()

    @property
    def public_id(self) -> str:
        """Return the canonical flat id, falling back to the storage id."""
        return self.canonical_id or self.id

    @property
    def ordered_outputs(self) -> tuple[ContentType, ...]:
        """Return deterministic content types of the profile recipe."""
        return self.recipe_outputs or (content_type_of(self.profile_type),)

    @property
    def outputs(self) -> frozenset[ContentType]:
        """Return the content types the profile can produce."""
        return frozenset(self.ordered_outputs)


def content_type_of(profile_type: ProfileType) -> ContentType:
    """Return the content type a profile type produces."""
    return ContentType.VIDEO if profile_type is ProfileType.SHORTS else ContentType.PHOTO


__all__ = [
    "CANONICAL_PROFILE_RE",
    "ContentIdConfig",
    "LanguageEntry",
    "PipelineBlock",
    "ProfileIdentity",
    "ProfileInfo",
    "ProfileType",
    "ProductionMethod",
    "RegistryProfile",
    "ThemeEntry",
    "allocate_canonical_id",
    "content_type_of",
    "is_canonical_profile_id",
]
