"""Validated generation data of one supplier and its parts.

The loader reads ``data_dir/suppliers/<supplier_id>/supplier.yaml`` and its
JSON graphs into these frozen records. Variants, server overrides, checks, QA,
length jitter and ComfyUI node references travel together so a flow never
reads a half-validated supplier.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class SupplierGraph:
    """One parsed ComfyUI graph of a supplier."""

    name: str
    path: Path
    document: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class SupplierVariant:
    """One video variant with its prompt and sample graph."""

    id: str
    prompt_key: str
    prompt: str
    graph: SupplierGraph


@dataclass(frozen=True, slots=True)
class SupplierServer:
    """Allowed GPUs, image and server overrides of a supplier."""

    gpus: tuple[str, ...]
    image: str
    max_cost_per_hour: float
    max_inet_cost_per_gb: float
    inet_down: int
    server_ready_timeout: int
    comfy_health_timeout: int
    cold_start_timeout: int
    video_timeout: int
    image_gb: float
    video_gb: float
    avg_video_min: float


@dataclass(frozen=True, slots=True)
class SupplierChecks:
    """Deterministic video checks of a supplier."""

    width: int
    height: int
    fps: int
    duration_seconds: float
    duration_tolerance: float
    min_bytes: int
    audio: str | None

    @property
    def min_duration(self) -> float:
        """Return the shortest allowed duration."""
        return self.duration_seconds - self.duration_tolerance

    @property
    def max_duration(self) -> float:
        """Return the longest allowed duration."""
        return self.duration_seconds + self.duration_tolerance


@dataclass(frozen=True, slots=True)
class SupplierQuestion:
    """One Clef question of a supplier."""

    kind: str
    instructions: str


@dataclass(frozen=True, slots=True)
class SupplierQA:
    """Clef questions, thresholds and frame count of a supplier."""

    questions: Mapping[str, SupplierQuestion]
    thresholds: Mapping[str, float]
    frames: int


@dataclass(frozen=True, slots=True)
class SupplierJitter:
    """Allowed range of the random video length in frames."""

    length_min: int
    length_max: int


@dataclass(frozen=True, slots=True)
class SupplierComfy:
    """ComfyUI nodes and the encode graph shared by all variants."""

    encode_graph: SupplierGraph
    prompt_node: str
    seed_node: str
    output_node: str
    length_node: str


@dataclass(frozen=True, slots=True)
class SupplierData:
    """Validated generation data of one supplier."""

    supplier_id: str
    directory: Path
    description: str | None
    variants: tuple[SupplierVariant, ...]
    server: SupplierServer
    checks: SupplierChecks
    qa: SupplierQA
    jitter: SupplierJitter
    comfy: SupplierComfy
