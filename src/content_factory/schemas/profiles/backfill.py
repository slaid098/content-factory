"""Result types of the one-shot profile registry backfill."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class BackfillSkip:
    """One profile that stayed out of the registry and the reason why."""

    profile_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class BackfillResult:
    """What one backfill run changed or refused to index."""

    indexed: tuple[str, ...]
    skipped: tuple[BackfillSkip, ...]
    added_languages: tuple[str, ...]

    @property
    def changed(self) -> bool:
        """Return whether the run wrote at least one row."""
        return bool(self.indexed or self.added_languages)
