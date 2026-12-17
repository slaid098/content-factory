"""Declarative quality checks of a profile.

A profile may declare additional checks next to the mandatory deterministic
gate. The profile files stay the source of truth: the loader resolves every
inline value or relative prompt file once and passes the immutable descriptor
to the adapters and the read-only API contract.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from content_factory.exceptions.generator import ProfileError

CHECK_KINDS: tuple[str, ...] = ("deterministic", "clef", "llm")
"""Kinds of a declarative profile check."""

CHECK_STAGES: tuple[str, ...] = (
    "generation",
    "text",
    "assembly",
    "uniq",
    "qc",
    "source",
    "final",
    "delivery",
)
"""Known pipeline stages a profile check may name."""

EXECUTABLE_CHECK_STAGES: tuple[str, ...] = ("qc", "uniq")
"""Stages whose flows actually run declarative profile checks."""

CHECK_ARTIFACTS: tuple[str, ...] = ("card", "text", "video")
"""Explicit LLM check artifacts; omitted means automatic selection."""

REASONING_EFFORTS: tuple[str, ...] = ("none", "low", "high", "max")
"""Allowed reasoning effort values of an LLM check."""

MANDATORY_DETERMINISTIC_IDS: frozenset[str] = frozenset(
    {
        "uniq_qc",
        "mp4",
        "check_video",
        "image",
        "check_image",
        "safety",
    }
)
"""Deterministic base checks that a profile cannot disable."""

DETERMINISTIC_IDS: frozenset[str] = MANDATORY_DETERMINISTIC_IDS | frozenset(
    {"check_declared", "source", "video", "photo"}
)
"""Known deterministic check identifiers."""


@dataclass(frozen=True, slots=True)
class ProfileCheck:
    """One validated check entry of ``profile.yaml``."""

    id: str
    kind: str
    enabled: bool
    stage: str
    params: Mapping[str, object] = field(default_factory=dict)
    artifact: str | None = None
    thresholds: Mapping[str, float] = field(default_factory=dict)
    prompt: str | None = None
    prompt_link: str | None = None
    questions: Mapping[str, str] = field(default_factory=dict)
    questions_link: str | None = None
    rubric: str | None = None
    rubric_link: str | None = None
    criteria: tuple[str, ...] = ()
    criteria_link: str | None = None
    criteria_prompts: Mapping[str, str] = field(default_factory=dict)
    floors: Mapping[str, int] = field(default_factory=dict)
    pass_score: int | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    frames: int | None = None
    attempts: int | None = None
    timeout_seconds: float | None = None
    name: str | None = None
    description: str | None = None

    def __post_init__(self) -> None:
        """Reject an unknown reasoning effort even for a row built outside YAML.

        Raises:
            ProfileError: ``reasoning_effort`` is neither ``None`` nor one of
                the allowed reasoning effort values.
        """
        if self.reasoning_effort is None:
            return
        if self.reasoning_effort not in REASONING_EFFORTS:
            allowed = ", ".join(REASONING_EFFORTS)
            raise ProfileError(
                f"проверка {self.id}: reasoning_effort должен быть одним из {allowed}"
            )

    @property
    def param_frames(self) -> int | None:
        """Return the frame count of this check or of its params."""
        return self.frames if self.frames is not None else _param_int(self.params, "frames")

    @property
    def param_attempts(self) -> int | None:
        """Return the attempt count of this check or of its params."""
        return self.attempts if self.attempts is not None else _param_int(self.params, "attempts")

    @property
    def param_timeout(self) -> float | None:
        """Return the timeout of this check or of its params."""
        if self.timeout_seconds is not None:
            return self.timeout_seconds
        for key in ("timeout_seconds", "timeout"):
            value = self.params.get(key)
            if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
                return float(value)
        return None

    @property
    def prompt_links(self) -> tuple[str, ...]:
        """Return links of prompt sources used by this check."""
        links: list[str] = []
        if self.prompt_link:
            links.append(self.prompt_link)
        if self.questions_link:
            links.append(self.questions_link)
        if self.criteria_link:
            links.append(self.criteria_link)
        elif self.criteria or self.criteria_prompts:
            links.append(f"profile.yaml#checks.{self.id}.criteria")
        if self.rubric_link:
            links.append(self.rubric_link)
        return tuple(links)


def resolve_llm_artifact(check: ProfileCheck, profile: Any) -> str:
    """Resolve an explicit LLM artifact or pick one from the profile pipeline."""
    if check.artifact is not None:
        return check.artifact
    method = getattr(profile, "method", None)
    value = getattr(method, "value", method)
    pipeline = getattr(profile, "pipeline", ()) or ()
    stages = {getattr(block, "value", block) for block in pipeline}
    if value == "uniqueization" and "text" not in stages:
        return "video"
    return "card"


@dataclass(frozen=True, slots=True)
class CheckContext:
    """Everything a profile check may read about one checked copy."""

    profile: Any
    profile_id: str
    source_path: str
    copy_index: int
    run_id: str
    item: str
    published_path: str
    output_sha256: str
    source_sha256: str
    output_path: Path
    data_dir: Path
    now: datetime
    attempt: int = 0
    artifact_text: str | None = None


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Compact outcome of one profile check."""

    id: str
    kind: str
    status: str
    reason: str | None = None

    def as_dict(self) -> dict[str, str]:
        """Return the compact stored representation."""
        data = {"id": self.id, "kind": self.kind, "status": self.status}
        if self.reason:
            data["reason"] = self.reason
        return data


@dataclass(frozen=True, slots=True)
class CheckRun:
    """Aggregate decision of every selected profile check of one copy."""

    passed: bool
    transient: bool = False
    permanent: bool = False
    reason: str | None = None
    results: tuple[CheckResult, ...] = field(default_factory=tuple)

    def results_json(self) -> str | None:
        """Serialize check results compactly for the QC row and attempt."""
        if not self.results:
            return None
        return json.dumps(
            [result.as_dict() for result in self.results],
            ensure_ascii=False,
            separators=(",", ":"),
        )


def _param_int(params: Mapping[str, object], key: str) -> int | None:
    """Read one positive integer from check params."""
    value = params.get(key)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


__all__ = [
    "CHECK_ARTIFACTS",
    "CHECK_KINDS",
    "CHECK_STAGES",
    "DETERMINISTIC_IDS",
    "EXECUTABLE_CHECK_STAGES",
    "MANDATORY_DETERMINISTIC_IDS",
    "REASONING_EFFORTS",
    "CheckContext",
    "CheckResult",
    "CheckRun",
    "ProfileCheck",
    "resolve_llm_artifact",
]
