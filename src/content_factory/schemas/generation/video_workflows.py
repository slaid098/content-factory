"""Two per-video ComfyUI prompts of one generation video."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class VideoWorkflows:
    """Two per-video prompts: encode the variant and sample the video."""

    encode: dict[str, Any]
    sample: dict[str, Any]
