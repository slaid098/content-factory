"""Validated configuration DTO of the local publish cube."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PublishCubeConfig:
    """Stock address and content type of one publish batch."""

    type: str
    niche: str
    language: str
    profile_id: str | None = None
    origin: str = "generation"
    uniq_input: str = "uniq"


__all__ = ["PublishCubeConfig"]
