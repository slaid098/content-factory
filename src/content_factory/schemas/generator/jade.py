"""Jade verdict contract: criteria, floors, threshold and the result DTO."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

CRITERIA: tuple[str, ...] = ("hook", "scene", "punch", "voice", "audience", "variety", "format")
"""Criteria of the rubric in report order."""

FLOORS: Mapping[str, int] = {
    "hook": 6,
    "scene": 6,
    "punch": 6,
    "voice": 5,
    "audience": 5,
    "variety": 5,
    "format": 7,
}
"""Lowest acceptable score of each criterion (0–10)."""

PASS_SCORE = 80
"""Lowest total score in percent of the 70-point maximum."""


@dataclass(frozen=True, slots=True)
class JadeSettings:
    """Jade gate settings of one profile.

    A profile may override the built-in rubric, the total threshold, some of
    the per-criterion floors and the judge model. ``rubric`` holds the already
    read text, not the file name.
    """

    rubric: str | None = None
    pass_score: int = PASS_SCORE
    floors: Mapping[str, int] = field(default_factory=lambda: dict(FLOORS))
    model: str | None = None


@dataclass(frozen=True, slots=True)
class JadeVerdict:
    """Result of one judging pass over one card."""

    score: int
    scores: Mapping[str, int]
    reasons: Mapping[str, str]
    failed: tuple[str, ...]

    @property
    def passed(self) -> bool:
        """Return whether the card may be published."""
        return not self.failed

    def summary(self) -> str:
        """Return a one-line verdict for logs and error messages."""
        if self.passed:
            return f"Jade {self.score}/100: принято"
        return f"Jade {self.score}/100: отклонено ({', '.join(self.failed)})"

    def feedback(self) -> str:
        """Return the rewrite instruction shown to the writer model."""
        lines = [f"Предыдущий текст отклонён гейтом Jade: {self.score}/100."]
        for name in CRITERIA:
            lines.append(f"- {name} {self.scores[name]}/10: {self.reasons.get(name, '')}")
        lines.append(
            "Перепиши карточку целиком по правилам профиля, исправив в первую "
            "очередь проваленные критерии. Верни ответ в том же формате."
        )
        return "\n".join(lines)


__all__ = ["CRITERIA", "FLOORS", "PASS_SCORE", "JadeSettings", "JadeVerdict"]
