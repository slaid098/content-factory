"""Refill decision of one profile and content type."""

from __future__ import annotations

from dataclasses import dataclass

from content_factory.schemas.content.delivery import ContentType


@dataclass(frozen=True, slots=True)
class RefillDecision:
    """One profile and content type that need a refill and how many to add."""

    profile_id: str
    count: int
    target: int
    refill_at: int
    content_type: ContentType


__all__ = ["RefillDecision"]
