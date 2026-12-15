"""Read-model cards and modifiers of the unified profile prompt library."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class LibraryCard:
    """One prompt card of a role with stable identity and display text."""

    id: str
    title: str
    description: str
    body: str
    values: Mapping[str, object] = field(default_factory=dict)
    overridden: bool = False


@dataclass(frozen=True, slots=True)
class LibraryModifier:
    """A prompt modifier kept outside the card roles (for example negative)."""

    id: str
    title: str
    description: str
    body: str


__all__ = ["LibraryCard", "LibraryModifier"]
