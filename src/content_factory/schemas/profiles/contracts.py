"""Explicit title policy contract of the four active production profiles.

The migration is deliberately not a universal title converter: it names
exactly four profiles and the title mode each one must declare. The files in
``services/profile_contracts`` only read a profile, rewrite ``delivery.title``
and validate the result.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from content_factory.schemas.profiles.delivery import TitleMode

FIXED_PROFILES = ("dating/profile_1", "dating/profile_2")
GENERATED_PROFILE = "psychology/profile_9"
NONE_PROFILE = "uniq/shorts_ru"
CONTRACT_PROFILES = (*FIXED_PROFILES, GENERATED_PROFILE, NONE_PROFILE)

ContractStatus = Literal["update", "unchanged", "blocked"]


@dataclass(frozen=True, slots=True)
class TitleContract:
    """Target title mode of one active profile."""

    profile_id: str
    mode: TitleMode


TITLE_CONTRACTS = (
    TitleContract(FIXED_PROFILES[0], TitleMode.FIXED),
    TitleContract(FIXED_PROFILES[1], TitleMode.FIXED),
    TitleContract(GENERATED_PROFILE, TitleMode.GENERATED),
    TitleContract(NONE_PROFILE, TitleMode.NONE),
)


@dataclass(slots=True)
class ContractAction:
    """One profile YAML that should be updated or left alone."""

    profile_id: str
    path: Path
    mode: TitleMode
    status: ContractStatus
    data: dict[str, Any] | None = None
    reason: str | None = None


@dataclass(slots=True)
class ContractPlan:
    """Everything apply will do, plus the reasons that forbid it."""

    profiles_dir: Path
    actions: list[ContractAction] = field(default_factory=list)

    @property
    def errors(self) -> list[str]:
        """Return the blocking reason of every profile that cannot be migrated."""
        return [
            action.reason
            for action in self.actions
            if action.status == "blocked" and action.reason is not None
        ]

    @property
    def has_changes(self) -> bool:
        """Return whether apply would rewrite at least one profile."""
        return any(action.status == "update" for action in self.actions)


__all__ = [
    "CONTRACT_PROFILES",
    "FIXED_PROFILES",
    "GENERATED_PROFILE",
    "NONE_PROFILE",
    "TITLE_CONTRACTS",
    "ContractAction",
    "ContractPlan",
    "ContractStatus",
    "TitleContract",
]
