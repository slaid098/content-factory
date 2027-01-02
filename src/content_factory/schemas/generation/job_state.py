"""Observed state of one queued ComfyUI prompt."""

from __future__ import annotations

from dataclasses import dataclass

from content_factory.schemas.generator.output import OutputFile


@dataclass(frozen=True, slots=True)
class JobState:
    """Observed state of one queued prompt."""

    status: str
    output: OutputFile | None = None
    reason: str = ""
