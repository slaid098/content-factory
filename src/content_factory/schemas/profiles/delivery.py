"""Delivery sidecar policy of one generator profile."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

MAX_TITLE_LENGTH = 100
MAX_TITLE_RULES_LENGTH = 4000


class TitleMode(StrEnum):
    """How the video titles of one profile are chosen."""

    NONE = "none"
    FIXED = "fixed"
    GENERATED = "generated"


@dataclass(frozen=True, slots=True)
class TitleConfig:
    """Title mode of a profile and the settings of that mode.

    ``fixed`` carries the single title in ``value``; ``generated`` carries the
    model and the editorial rules of the profile. ``none`` has no settings.
    """

    mode: TitleMode = TitleMode.NONE
    value: str | None = None
    model: str | None = None
    rules: str | None = None


@dataclass(frozen=True, slots=True)
class DeliveryInfo:
    """Title policy and hashtags written into the sidecar of a profile."""

    title: TitleConfig = field(default_factory=TitleConfig)
    hashtags: tuple[str, ...] = ()


class TitlePolicy(Protocol):
    """Whether a profile needs generated titles and the title of one file."""

    needs_generation: bool
    model: str | None
    rules: str | None

    def title_for(self, sha256: str, stored: Mapping[str, str]) -> str | None:
        """Return the video title, or ``None`` when the file has none."""
        ...


__all__ = [
    "DeliveryInfo",
    "MAX_TITLE_LENGTH",
    "MAX_TITLE_RULES_LENGTH",
    "TitleConfig",
    "TitleMode",
    "TitlePolicy",
]
