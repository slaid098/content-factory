"""CF-side contract of the result file of the external uniq engine.

The engine owns effects, seeds, ranges and QC. Content Factory only reads the
metadata it needs to decide whether a produced file may become a source of the
profile: the schema version, the completion status, the hash of the output and
the QC verdict. ``effects`` and ``qc`` stay opaque JSON, and unknown top-level
fields are kept so a newer engine does not break an older CF reader.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator

UNIQ_SCHEMA_VERSION = "1"
"""Schema version written and accepted by this CF release."""

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_SUPPORTED_SCHEMA_VERSIONS = frozenset({"1", 1})


class UniqStatus(StrEnum):
    """Outcome the engine reports for one render attempt."""

    COMPLETED = "completed"
    FAILED = "failed"
    QC_FAILED = "qc_failed"


class UniqResult(BaseModel):
    """Result file of one ``video-uniq-engine render`` call.

    A ``completed`` result must carry the metadata the next production steps
    need. A ``failed`` result must explain the failure; a ``qc_failed`` result
    is retryable by contract. Unknown fields are allowed and preserved.

    Attributes:
        schema_version: Contract version of the result file.
        status: Engine outcome of the attempt.
        engine_version: Version of the engine that rendered the copy.
        output_sha256: Lowercase SHA-256 of the rendered MP4.
        qc: Opaque QC document; ``passed`` is the only field CF reads.
        error: Human-readable reason of a failed or rejected attempt.
        seed: Engine seed of the attempt.
        recipe_version: Version of the engine recipe used for the render.
        effects: Opaque list or mapping of applied effects.
        params: Opaque render parameters owned by the engine.
        timings_ms: Opaque timing document owned by the engine.
    """

    model_config = ConfigDict(extra="allow")

    schema_version: int | str
    status: UniqStatus
    engine_version: str | None = None
    output_sha256: str | None = None
    qc: dict[str, Any] | None = None
    error: str | None = None
    seed: int | None = None
    recipe_version: str | None = None
    effects: Any = None
    params: Any = None
    timings_ms: Any = None

    @model_validator(mode="after")
    def _validate_status_payload(self) -> UniqResult:
        """Require the payload each status promises.

        Returns:
            The validated result.

        Raises:
            ValueError: A completed result misses required metadata or a
                failed result has no reason.
        """
        if self.status is UniqStatus.COMPLETED:
            _require_completed(self)
        elif self.status is UniqStatus.FAILED and not _text(self.error):
            raise ValueError("failed result без error")
        return self


@dataclass(frozen=True, slots=True)
class RenderedCopy:
    """Validated MP4 and its result document inside one attempt directory.

    Attributes:
        output: MP4 written by the engine.
        result: Result JSON written by the engine.
        model: Validated result contract.
        raw_result: Raw bytes of the result document.
        sha256: SHA-256 of the MP4.
        size: Size of the MP4 in bytes.
    """

    output: Path
    result: Path
    model: UniqResult
    raw_result: bytes
    sha256: str
    size: int


@dataclass(frozen=True, slots=True)
class PreflightResult:
    """Verdict of the external engine check before an automatic run.

    Attributes:
        ok: Whether the engine matches the CF render contract.
        reason: Short log-safe reason when ``ok`` is false.
    """

    ok: bool
    reason: str | None = None


def supports_schema_version(value: object) -> bool:
    """Return whether *value* is a schema version this CF release reads."""
    return value in _SUPPORTED_SCHEMA_VERSIONS


def sha256_text(value: object) -> str | None:
    """Return a normalized lowercase SHA-256, or ``None`` when malformed."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return text if _SHA256_RE.fullmatch(text) else None


def qc_passed(result: UniqResult) -> bool:
    """Return whether the opaque QC document reports a pass."""
    return result.qc is not None and result.qc.get("passed") is True


def _require_completed(result: UniqResult) -> None:
    """Reject a completed result that misses required metadata."""
    missing = [
        name for name in ("engine_version", "recipe_version") if not _text(getattr(result, name))
    ]
    if sha256_text(result.output_sha256) is None:
        missing.append("output_sha256")
    if result.qc is None:
        missing.append("qc")
    if result.seed is None:
        missing.append("seed")
    for name in ("effects", "params", "timings_ms"):
        if getattr(result, name) is None:
            missing.append(name)
    if missing:
        raise ValueError(f"completed result без обязательных полей: {missing}")
    if not qc_passed(result):
        raise ValueError("completed result без qc.passed=true")


def _text(value: object) -> str:
    """Return stripped text of a scalar, or an empty string."""
    return str(value).strip() if value is not None else ""


__all__ = [
    "UNIQ_SCHEMA_VERSION",
    "RenderedCopy",
    "UniqResult",
    "UniqStatus",
    "qc_passed",
    "sha256_text",
    "supports_schema_version",
]
