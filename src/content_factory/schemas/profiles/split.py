"""Explicit mapping, plan and result of the production profile split.

The migration is deliberately not a universal profile converter: the operator
names exactly three active profiles, the required ``uniq/shorts_ru`` profile
and an optional split of a combined video+photo profile. These values are the
public contract of the migration; the files in ``services/profile_split``
only read the mapping and act on it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileType,
)
from content_factory.schemas.steps.settings import PhotoGoal

ACTIVE_PIPELINE = (
    PipelineBlock.GENERATION,
    PipelineBlock.TEXT,
    PipelineBlock.ASSEMBLY,
)
UNIQ_PIPELINE = (PipelineBlock.UNIQ, PipelineBlock.QC, PipelineBlock.ASSEMBLY)
REQUIRED_UNIQ_PROFILE = "uniq/shorts_ru"
DEFAULT_PRODUCTION = [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}]
POSTS_PRODUCTION = [{"producer": "card", "type": "photo", "qa": ["image"]}]

ActionStatus = Literal["create", "update", "unchanged", "blocked"]


@dataclass(frozen=True, slots=True)
class SplitMapping:
    """Identity of the new posts profile that receives the photo stock."""

    profile_id: str
    profile_type: ProfileType
    method: ProductionMethod
    pipeline: tuple[PipelineBlock, ...]


@dataclass(frozen=True, slots=True)
class ActiveMapping:
    """One of the three working profiles and its explicit identity."""

    profile_id: str
    profile_type: ProfileType
    method: ProductionMethod
    pipeline: tuple[PipelineBlock, ...]
    split: SplitMapping | None = None


@dataclass(frozen=True, slots=True)
class UniqMapping:
    """An explicitly created uniqueization profile."""

    profile_id: str
    profile_type: ProfileType
    method: ProductionMethod
    language: str
    engine_profile: str
    pipeline: tuple[PipelineBlock, ...]
    theme: str = "uniq"


@dataclass(frozen=True, slots=True)
class MappingConfig:
    """The whole operator mapping: three active profiles and uniq profiles."""

    profiles: tuple[ActiveMapping, ...]
    uniq: tuple[UniqMapping, ...]


@dataclass(slots=True)
class YamlAction:
    """One profile YAML that should be created, updated or left alone."""

    profile_id: str
    path: Path
    status: ActionStatus
    data: dict[str, Any] | None = None


@dataclass(slots=True)
class SplitStockPlan:
    """Photo files, database rows and the legacy goal of one split."""

    files: list[tuple[Path, Path]] = field(default_factory=list)
    rows: list[tuple[str, str]] = field(default_factory=list)
    goal: PhotoGoal | None = None

    @property
    def has_changes(self) -> bool:
        """Return whether the split still has a file, row or goal to move."""
        return bool(self.files or self.rows or self.goal is not None)


@dataclass(slots=True)
class SplitPlan:
    """The planned split of one combined video+photo profile."""

    source_profile_id: str
    target_profile_id: str
    yaml: YamlAction
    assets: list[tuple[Path, Path]] = field(default_factory=list)
    stock: SplitStockPlan = field(default_factory=SplitStockPlan)

    @property
    def has_changes(self) -> bool:
        """Return whether the split still has anything to create or move."""
        return (
            self.yaml.status in {"create", "update"} or bool(self.assets) or self.stock.has_changes
        )


@dataclass(frozen=True, slots=True)
class ArchivePlan:
    """One unused profile directory that leaves the active registry."""

    profile_id: str
    source: Path
    destination: Path


@dataclass(slots=True)
class MigrationPlan:
    """Everything apply will do, plus the reasons that forbid it."""

    data_dir: Path
    mapping: MappingConfig
    active: list[YamlAction]
    uniq: list[YamlAction]
    splits: list[SplitPlan]
    archive: list[ArchivePlan]
    existing: tuple[str, ...]
    blockers: list[str]

    @property
    def has_changes(self) -> bool:
        """Return whether apply would touch any profile, file or row."""
        if any(action.status in {"create", "update"} for action in self.active + self.uniq):
            return True
        if any(split.has_changes for split in self.splits):
            return True
        return bool(self.archive)


@dataclass(slots=True)
class ApplyResult:
    """What apply actually created, updated, moved and archived."""

    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    archived: list[str] = field(default_factory=list)
    files: int = 0
    rows: int = 0
    goals: int = 0

    @property
    def changed(self) -> bool:
        """Return whether apply changed anything."""
        return bool(
            self.created or self.updated or self.archived or self.files or self.rows or self.goals
        )


__all__ = [
    "ACTIVE_PIPELINE",
    "DEFAULT_PRODUCTION",
    "POSTS_PRODUCTION",
    "REQUIRED_UNIQ_PROFILE",
    "UNIQ_PIPELINE",
    "ActionStatus",
    "ActiveMapping",
    "ApplyResult",
    "ArchivePlan",
    "MappingConfig",
    "MigrationPlan",
    "SplitMapping",
    "SplitPlan",
    "SplitStockPlan",
    "UniqMapping",
    "YamlAction",
]
