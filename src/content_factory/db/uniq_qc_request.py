"""Request objects and resolved fields of uniq QC transitions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.db.uniq_qc import UniqQc

_KEEP = object()


def _pick(value: object, fallback: object) -> object:
    """Return *value* unless the caller left the previous field untouched."""
    return fallback if value is _KEEP else value


@dataclass(frozen=True, slots=True)
class _PassRequest:
    """Everything one QC pass needs to transition the row and its item."""

    owner: str
    output_sha256: str
    result_sha256: str
    run_id: str
    profile: str
    file: str
    source_path: str
    release_status: str
    frames: int | None
    source_sha256: str | None
    content_id_status: object
    content_id_reason: object
    similarity_original: object
    similarity_max_sibling: object
    check_results: object
    check_reason: object
    attempt: int | None
    attempt_status: str
    stamp: str


def _resolved_fields(
    qc: UniqQc,
    *,
    content_id_status: object,
    content_id_reason: object,
    similarity_original: object,
    similarity_max_sibling: object,
    check_results: object = _KEEP,
    check_reason: object = _KEEP,
) -> tuple[object, object, object, object, object, object]:
    """Return the Content ID and check fields, keeping stored values by default."""
    return (
        _pick(content_id_status, qc.content_id_status),
        _pick(content_id_reason, qc.content_id_reason),
        _pick(similarity_original, qc.similarity_original),
        _pick(similarity_max_sibling, qc.similarity_max_sibling),
        _pick(check_results, qc.check_results),
        _pick(check_reason, qc.check_reason),
    )


@dataclass(frozen=True, slots=True)
class _QualityRequest:
    """Everything one quality rejection needs to move QC, claim and item."""

    statement: str
    owner: str
    reason: str
    claim_run_id: str
    claim_profile: str
    claim_item: str
    claim_published_path: str
    content_id_status: object
    content_id_reason: object
    similarity_original: object
    similarity_max_sibling: object
    check_results: object
    check_reason: object
    attempt: int | None
    claim_statement: str
    claim_params: tuple[object, ...]
    retry: bool
    stamp: str


__all__ = [
    "_KEEP",
    "_PassRequest",
    "_QualityRequest",
    "_pick",
    "_resolved_fields",
]
