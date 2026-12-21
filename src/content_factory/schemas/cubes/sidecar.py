"""Validated configuration DTO of the local sidecar cube."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class SidecarCubeConfig:
    """Additional payload fields merged into every written sidecar."""

    fields: Mapping[str, Any] = field(default_factory=dict)


__all__ = ["SidecarCubeConfig"]
