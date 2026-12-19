"""Exact scene prompt provenance of one submitted generation attempt."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ScenePrompt:
    """Scene prompt, negative prompt and seed read from an assembled graph."""

    prompt: str
    negative_prompt: str | None
    seed: int


@dataclass(frozen=True, slots=True)
class PromptProvenance:
    """One stored ``generator_prompts`` row."""

    run_id: str
    profile: str
    file: str
    attempt: int
    prompt_id: str
    look_id: str | None
    prompt: str
    negative_prompt: str | None
    seed: int
    created_at: str


__all__ = ["PromptProvenance", "ScenePrompt"]
