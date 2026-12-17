"""Text model contract shared by the generator and profile description."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

DEFAULT_USER_MESSAGE = "Сгенерируй один текст для одного видео."


class TextWriter(Protocol):
    """Port of the OpenAI-compatible text model."""

    def write(self, system_prompt: str, user_prompt: str = DEFAULT_USER_MESSAGE) -> str:
        """Return the raw answer of the model for one request."""
        ...


@dataclass(frozen=True, slots=True)
class TextProvenance:
    """Accepted card of one item and the circumstances of its generation.

    The fields mirror one ``generator_texts`` row. Verdict fields stay empty
    when the profile has no Jade gate; ``text_json`` is the same document the
    text step saved to ``text/<stem>.json``.
    """

    run_id: str
    profile: str
    file: str
    stock_stem: str
    text_json: str
    writer_model: str
    judge_model: str | None
    prompt_sha256: str
    rubric_sha256: str | None
    verdict_score: int | None
    verdict_scores: Mapping[str, int]
    verdict_reasons: Mapping[str, str]
    verdict_failed: tuple[str, ...]
    attempts: int
    created_at: str
    title: str | None = None
    topic_id: int | None = None
    topic_text: str | None = None
    prompt_card_id: str | None = None
    prompt_version: int | None = None
    check_results: tuple[Mapping[str, Any], ...] = ()


__all__ = ["DEFAULT_USER_MESSAGE", "TextProvenance", "TextWriter"]
