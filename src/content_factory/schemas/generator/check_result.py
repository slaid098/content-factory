"""Aggregate verdict of all LLM text checks of one card."""

from __future__ import annotations

from dataclasses import dataclass

from content_factory.schemas.generator.checks import TextCheckVerdict


@dataclass(frozen=True, slots=True)
class TextChecksResult:
    """Aggregate verdict of all text checks of one card."""

    verdicts: tuple[TextCheckVerdict, ...] = ()

    @property
    def passed(self) -> bool:
        """Return whether every check passed."""
        return all(verdict.passed for verdict in self.verdicts)

    def feedback(self) -> str:
        """Return rewrite feedback for every failed check; empty when passed."""
        failed = [verdict for verdict in self.verdicts if not verdict.passed]
        return "\n\n".join(verdict.feedback() for verdict in failed)


__all__ = ["TextChecksResult"]
