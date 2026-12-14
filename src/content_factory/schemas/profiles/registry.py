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
class ProfileInfo:
    """Profile fields needed to plan production and count its stock.

    The registry reads only ``profile.yaml``; prompts, fonts and appearance
    cards are validated later by the method-specific loader. A profile has
    exactly one ``profile_type`` and one ``method``; its ``pipeline`` lists
    the flow blocks that may create work for it.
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

    @property
    def outputs(self) -> frozenset[ContentType]:
        """Return the single content type of the profile."""
        return frozenset({content_type_of(self.profile_type)})


def content_type_of(profile_type: ProfileType) -> ContentType:
    """Return the content type a profile type produces."""
    return ContentType.VIDEO if profile_type is ProfileType.SHORTS else ContentType.PHOTO


__all__ = [
    "PipelineBlock",
    "ProfileIdentity",
    "ProfileInfo",
    "ProfileType",
    "ProductionMethod",
    "content_type_of",
]
