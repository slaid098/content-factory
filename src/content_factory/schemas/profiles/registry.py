"""One profile as the registry sees it: type, method and pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.profiles.delivery import DeliveryInfo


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
    deliverable: bool = True
    language_title: str = ""

    @property
    def outputs(self) -> frozenset[ContentType]:
        """Return the single content type of the profile."""
        return frozenset({content_type_of(self.profile_type)})


def content_type_of(profile_type: ProfileType) -> ContentType:
    """Return the content type a profile type produces."""
    return ContentType.VIDEO if profile_type is ProfileType.SHORTS else ContentType.PHOTO


__all__ = [
    "LanguageEntry",
    "PipelineBlock",
    "ProfileIdentity",
    "ProfileInfo",
    "ProfileType",
    "ProductionMethod",
    "RegistryProfile",
    "ThemeEntry",
    "content_type_of",
]
