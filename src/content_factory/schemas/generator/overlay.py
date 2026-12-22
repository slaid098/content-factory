"""Types of one overlay batch: prompts, plan, density and package.

An overlay is a silent clip of dense particles on a pure black background.
It is a production asset for the channel, not a stock item: these types never
reach the delivery API, the archive or the partner stock.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from content_factory.schemas.generator.server import RentOptions


class DensityClass(StrEnum):
    """Quality class of one overlay by the share of bright pixels."""

    BRAK = "брак"
    WEAK = "слабо"
    NORMAL = "норма"
    DENSE = "плотно"


@dataclass(frozen=True, slots=True)
class Density:
    """Measured share of bright pixels and its quality class."""

    share: float
    kind: DensityClass


@dataclass(frozen=True, slots=True)
class PromptConflict:
    """One candidate prompt that is too close to an existing overlay prompt."""

    prompt: str
    other_profile: str
    other_line: int
    ratio: float
    blocking: bool


@dataclass(frozen=True, slots=True)
class OverlayProfile:
    """Validated overlay profile, ready to plan and generate clips.

    ``min_density`` is the effective acceptance threshold: the loader raises a
    lower configured value to the channel norm, so a sparse clip never reaches
    the archive.

    The fields ``name``, ``gpu``, ``image``, ``max_cost`` and ``rent`` are
    exactly what :class:`~content_factory.services.generator.vast.VastSession`
    reads, so the same rental, journal and teardown code serves overlays.
    """

    name: str
    dir: Path
    count: int
    width: int
    height: int
    frames: int
    frames_jitter: int
    fps: int
    image: str
    gpu: str
    max_cost: float
    rent: RentOptions
    workflow: Mapping[str, Any]
    prompts: tuple[str, ...]
    min_density: float
    negative_prompt: str | None = None
    cfg: float | None = None
    workflow_roles: Mapping[str, str] | None = None

    @property
    def seconds(self) -> float:
        """Return the nominal clip length in seconds."""
        return self.frames / self.fps

    @property
    def slug(self) -> str:
        """Return the name safe for a file name, such as ``overlay_profile_17``."""
        return self.name.replace("/", "_")


@dataclass(frozen=True, slots=True)
class OverlayPlanItem:
    """One planned clip: prompt, seed, length and deterministic file name."""

    seq: int
    filename: str
    prompt: str
    seed: int
    frames: int


@dataclass(frozen=True, slots=True)
class OverlayPlan:
    """Plan of one overlay profile before any server is rented."""

    profile: str
    run_id: str
    width: int
    height: int
    fps: int
    items: tuple[OverlayPlanItem, ...]
    seconds: float
    max_cost: float = 1.0


@dataclass(frozen=True, slots=True)
class OverlayPackage:
    """Packed archive and visual preview of the accepted clips."""

    directory: Path
    archive: Path
    preview: Path
    clips: tuple[Path, ...]


@dataclass(frozen=True, slots=True)
class OverlayRun:
    """Outcome of one overlay batch.

    ``densities`` maps the file name to the measured share, including clips
    rejected by QA. ``generated`` counts clips made by this run, ``skipped``
    names the clips that were already on disk and passed QA.
    """

    plan: OverlayPlan
    accepted: tuple[Path, ...]
    rejected: tuple[tuple[Path, str], ...]
    skipped: tuple[Path, ...]
    densities: dict[str, float]
    package: OverlayPackage | None = None
    dry_run: bool = False
