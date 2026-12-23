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

UNIQ_SCHEMA_VERSION = "2"
"""Latest result schema version accepted by this CF release."""

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_SUPPORTED_SCHEMA_VERSIONS = frozenset({"1", 1, "2", 2})


class UniqStatus(StrEnum):
    """Outcome the engine reports for one render attempt."""

    COMPLETED = "completed"
    FAILED = "failed"
    QC_FAILED = "qc_failed"


class UniqError(BaseModel):
    """Reason of a failed attempt in the v2 result schema.

    Schema 1 stored a plain string. Schema 2 stores ``code`` and ``message``;
    ``retryable`` and any future field are opaque and preserved. CF reads only
    the code and the text, so a new engine field cannot break the reader.

    Attributes:
        code: Stable machine-readable reason, such as ``unknown_profile``.
        message: Human-readable reason safe for logs.
    """

    model_config = ConfigDict(extra="allow")

    code: str | None = None
    message: str | None = None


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
        error: Reason of a failed or rejected attempt: a v1 string or a v2
            ``{code, message}`` object.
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
    error: UniqError | str | None = None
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
        elif self.status is UniqStatus.FAILED and not error_text(self):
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
class ContentIdConfig:
    """Content ID thresholds of a legacy uniqueization profile.

    Both thresholds are optional in the YAML contract, but a checked copy is
    accepted only when both are declared: without them the gate is
    fail-closed and only the explicit canary flag accepts a ``not_checked``
    copy. The type lives here until the legacy loader is removed by R37.
    """

    max_similarity: float | None = None
    max_copy_similarity: float | None = None

    @property
    def configured(self) -> bool:
        """Return whether both similarity thresholds are declared."""
        return self.max_similarity is not None and self.max_copy_similarity is not None


@dataclass(frozen=True, slots=True)
class ContentIdVerdict:
    """Validated verdict of one Content ID check.

    Attributes:
        available: Whether the Content ID engine is connected.
        checked: Whether the engine actually compared the pair.
        similarity: Similarity in ``[0, 1]`` when checked, otherwise ``None``.
        reason: Optional reason of a stub or unchecked verdict.
    """

    available: bool
    checked: bool
    similarity: float | None
    reason: str | None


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


def error_text(result: UniqResult) -> str:
    """Return the normalized reason of a result for logs and errors.

    A v1 result carries a plain string. A v2 result carries an object; the
    code stays in the text when it differs from the message, so a permanent
    engine code is never lost on the way to the claim and the alert.
    """
    error = result.error
    if isinstance(error, str):
        return error.strip()
    if not isinstance(error, UniqError):
        return ""
    code = (error.code or "").strip()
    message = (error.message or "").strip()
    if code and message and code not in message:
        return f"{code}: {message}"
    return message or code


def error_code(result: UniqResult) -> str:
    """Return the lowercase engine error code, or an empty string.

    Schema 2 keeps the code inside the error object; schema 1 carried the
    optional code next to the message as the ``error_code`` field.
    """
    error = result.error
    if isinstance(error, UniqError) and error.code:
        return error.code.strip().lower()
    raw = (result.model_extra or {}).get("error_code")
    return str(raw).strip().lower() if raw is not None else ""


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
    "ContentIdConfig",
    "ContentIdVerdict",
    "RenderedCopy",
    "UniqError",
    "UniqResult",
    "UniqStatus",
    "error_code",
    "error_text",
    "qc_passed",
    "sha256_text",
    "supports_schema_version",
]
