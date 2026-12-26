"""Models of the rotating ``texts`` bank: sources, parsed bank and checks."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class BankSource:
    """One valid source text of the bank."""

    source_id: str
    text: str


@dataclass(frozen=True, slots=True)
class TextBank:
    """Parsed bank ready for the circular rotation."""

    bank_id: str
    sources: tuple[BankSource, ...]
    rejected: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TextChecks:
    """Validated rules applied to bank sources and paraphrased texts."""

    forbidden: tuple[str, ...]
    calls: tuple[str, ...]
    min_lines: int
    max_lines: int
    max_emoji: int
    first_person: bool


__all__ = ["BankSource", "TextBank", "TextChecks"]
