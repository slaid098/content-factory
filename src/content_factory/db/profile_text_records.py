"""Records returned by profile text storage operations.

The records are frozen dataclasses with attribute and mapping-style access, so
callers can either use typed fields or read them like database rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

_MISSING = object()


def _row_get(record: object, key: str, default: object = _MISSING) -> Any:
    """Read one record field by name as a database row does."""
    try:
        return getattr(record, key)
    except AttributeError:
        if default is _MISSING:
            raise KeyError(key) from None
        return default


@dataclass(frozen=True, slots=True)
class PromptRecord:
    """One prompt card of a profile."""

    id: int
    profile_id: str
    role: str
    card_id: str
    title: str
    description: str
    body: str
    position: int
    enabled: bool
    created_at: str
    updated_at: str

    def __getitem__(self, key: str) -> Any:
        """Return one field by name, as a database row does."""
        return _row_get(self, key)

    def get(self, key: str, default: object = None) -> Any:
        """Return one field by name or *default* when it is absent."""
        return _row_get(self, key, default)


@dataclass(frozen=True, slots=True)
class PromptVersionRecord:
    """One append-only version of a prompt card."""

    id: int
    prompt_id: int
    version: int
    title: str
    description: str
    body: str
    created_at: str

    def __getitem__(self, key: str) -> Any:
        """Return one field by name, as a database row does."""
        return _row_get(self, key)

    def get(self, key: str, default: object = None) -> Any:
        """Return one field by name or *default* when it is absent."""
        return _row_get(self, key, default)


@dataclass(frozen=True, slots=True)
class CheckRecord:
    """One declarative profile check as stored in the database."""

    profile_id: str
    check_id: str
    kind: str
    stage: str
    enabled: bool
    position: int
    name: str | None
    description: str | None
    model: str | None
    reasoning_effort: str | None
    prompt: str | None
    questions: dict[str, str]
    rubric: str | None
    criteria: tuple[str, ...]
    criteria_prompts: dict[str, str]
    floors: dict[str, int]
    pass_score: int | None
    thresholds: dict[str, float]
    params: dict[str, object]
    artifact: str | None
    frames: int | None
    attempts: int | None
    timeout_seconds: float | None
    created_at: str
    updated_at: str

    @property
    def id(self) -> str:
        """Return the check identifier under the ``ProfileCheck`` name."""
        return self.check_id

    def __getitem__(self, key: str) -> Any:
        """Return one field by name, as a database row does."""
        return _row_get(self, key)

    def get(self, key: str, default: object = None) -> Any:
        """Return one field by name or *default* when it is absent."""
        return _row_get(self, key, default)


@dataclass(frozen=True, slots=True)
class TopicRecord:
    """One topic of the anti-repeat pool of a profile."""

    id: int
    profile_id: str
    text: str
    active: bool
    last_used_at: str | None
    use_count: int
    created_at: str
    updated_at: str

    def __getitem__(self, key: str) -> Any:
        """Return one field by name, as a database row does."""
        return _row_get(self, key)

    def get(self, key: str, default: object = None) -> Any:
        """Return one field by name or *default* when it is absent."""
        return _row_get(self, key, default)


@dataclass(frozen=True, slots=True)
class TextSettings:
    """Writer model and recency windows of a profile."""

    profile_id: str
    writer_model: str | None
    writer_reasoning_effort: str | None
    topic_window: int
    title_window: int
    updated_at: str | None

    def __getitem__(self, key: str) -> Any:
        """Return one field by name, as a database row does."""
        return _row_get(self, key)

    def get(self, key: str, default: object = None) -> Any:
        """Return one field by name or *default* when it is absent."""
        return _row_get(self, key, default)


__all__ = [
    "CheckRecord",
    "PromptRecord",
    "PromptVersionRecord",
    "TextSettings",
    "TopicRecord",
]
