"""One planned video of a generation order."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class NewVideo:
    """One planned video of an order; the key is generated when omitted."""

    variant_id: str
    prompt_key: str
    seed: int
    length_frames: int
    key: str | None = None
