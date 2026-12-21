"""Validated configuration DTO of the universal Clef cube."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ClefCubeConfig(BaseModel):
    """Question set, thresholds and frame count of one Clef cube batch."""

    model_config = ConfigDict(frozen=True)

    questions: Mapping[str, Mapping[str, Any]]
    thresholds: Mapping[str, float]
    frames: int = Field(default=12, gt=0)
