"""Verdict of one LLM text check of a profile."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TextCheckVerdict:
    """Verdict of one LLM text check with its criteria, reasons and issues."""

    check_id: str
    name: str
    score: int
    failed: tuple[str, ...]
    scores: Mapping[str, int]
    reasons: Mapping[str, str]
    issues: tuple[str, ...]
    model: str
    reasoning_effort: str | None
    criteria: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        """Return whether the text passed this check."""
        return not self.failed

    @property
    def failed_criteria(self) -> tuple[str, ...]:
        """Return the failed criteria names, including ``total`` when rejected."""
        return self.failed

    @property
    def label(self) -> str:
        """Return a human-readable check label with both name and id."""
        return self.name if self.name == self.check_id else f"{self.name} ({self.check_id})"

    def summary(self) -> str:
        """Return a one-line verdict for logs and error messages."""
        if self.passed:
            return f"{self.label} {self.score}/100: принято"
        return f"{self.label} {self.score}/100: отклонено ({', '.join(self.failed)})"

    def feedback(self) -> str:
        """Return the rewrite instruction of this failed check for the writer."""
        lines = [f"Предыдущий текст отклонён гейтом {self.label}: {self.score}/100."]
        for name in self.criteria:
            lines.append(f"- {name} {self.scores[name]}/10: {self.reasons.get(name, '')}")
        if self.issues:
            lines.append("Замечания судьи:")
            lines.extend(f"- {issue}" for issue in self.issues)
        lines.append(
            "Перепиши карточку целиком по правилам профиля, исправив в первую "
            "очередь проваленные критерии. Верни ответ в том же формате."
        )
        return "\n".join(lines)


__all__ = ["TextCheckVerdict"]
