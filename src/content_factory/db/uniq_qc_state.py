"""Pending, passed and reset state of the uniq QC queue rows."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from content_factory.db.uniq_qc_sql import (
    _CLEAR_ATTEMPTS,
    _ENSURE_PENDING,
    _FAIL_EXHAUSTED,
    _INVALIDATE,
    _PASSED_COUNT,
    _PASSED_COUNT_EXCLUDING,
    _PASSED_SIBLINGS,
    _PENDING,
    _RESET,
)

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection


def count_passed(
    connection: Connection,
    *,
    profile_id: str,
    source_path: str,
    source_sha256: str,
    exclude_copy_index: int | None = None,
) -> int:
    """Return the number of QC-passed copies of one source version."""
    params: tuple[object, ...] = (profile_id, source_path, source_sha256)
    if exclude_copy_index is None:
        row = connection.execute(_PASSED_COUNT, params).fetchone()
    else:
        row = connection.execute(_PASSED_COUNT_EXCLUDING, (*params, exclude_copy_index)).fetchone()
    return 0 if row is None else int(row[0])


def passed_siblings(
    connection: Connection,
    *,
    profile_id: str,
    source_path: str,
    source_sha256: str,
    copy_index: int,
) -> tuple[str, ...]:
    """Return published paths of accepted sibling copies of the same source."""
    rows = connection.execute(
        _PASSED_SIBLINGS,
        (profile_id, source_path, source_sha256, copy_index),
    ).fetchall()
    return tuple(str(row["published_path"]) for row in rows if row["published_path"])


def reset_pending(
    connection: Connection,
    *,
    profile_id: str,
    source_path: str,
    copy_index: int,
    result_json: bytes | str,
    output_sha256: str,
    now: datetime,
) -> None:
    """Create or reset the pending check of one freshly completed claim.

    The call is part of the claim-completion transaction: a render that replaced
    the artifact starts a new QC attempt, and an old pass can never leak to the
    new bytes.
    """
    stamp = _stamp(now)
    connection.execute(
        _PENDING,
        (
            profile_id,
            source_path,
            copy_index,
            stamp,
            _result_sha256(result_json),
            output_sha256,
            stamp,
            stamp,
        ),
    )


def ensure_pending(
    connection: Connection,
    *,
    profile_id: str,
    source_path: str,
    copy_index: int,
    result_json: str | None,
    output_sha256: str | None,
    now: datetime,
) -> None:
    """Heal a completed-but-unjournaled claim whose QC row is missing."""
    stamp = _stamp(now)
    connection.execute(
        _ENSURE_PENDING,
        (
            profile_id,
            source_path,
            copy_index,
            stamp,
            None if result_json is None else _result_sha256(result_json),
            output_sha256,
            stamp,
            stamp,
        ),
    )


def fail_exhausted(
    connection: Connection,
    *,
    profile_id: str,
    source_path: str,
    copy_index: int,
    reason: str,
    now: datetime,
) -> bool:
    """Close an active QC row whose source version is already exhausted.

    The update runs inside the caller's transaction together with closing the
    claim and its journal item, so retention never sees a terminal claim paired
    with a still-active QC row.
    """
    stamp = _stamp(now)
    changed = connection.execute(
        _FAIL_EXHAUSTED,
        (
            stamp,
            reason,
            stamp,
            stamp,
            reason,
            profile_id,
            source_path,
            copy_index,
        ),
    ).rowcount
    return changed > 0


def invalidate_passed(
    connection: Connection,
    *,
    profile_id: str,
    source_path: str,
    copy_index: int,
    reason: str,
    now: datetime,
) -> bool:
    """Return a passed check to the queue after its artifact changed.

    The stock gate re-hashes the published MP4 and its result sidecar before a
    copy leaves the workflow. When either no longer matches the bytes the check
    passed, the pass is withdrawn and the next QC tick inspects the artifact
    again; the quality failure then returns the claim to the producer.

    Returns:
        ``True`` when a passed row was withdrawn.
    """
    stamp = _stamp(now)
    return transition(
        connection,
        _INVALIDATE,
        (
            stamp,
            reason,
            stamp,
            stamp,
            profile_id,
            source_path,
            copy_index,
        ),
    )


def reset_for_claim(
    connection: Connection,
    *,
    profile_id: str,
    source_path: str,
    copy_index: int,
    clear_attempts: bool = False,
) -> None:
    """Drop the check of a claim reused for a new source version.

    A new source version must never inherit the pass of the old bytes. The next
    completion creates a fresh pending row in the same transaction. With
    ``clear_attempts`` the terminal attempt records of the old source version
    are dropped as well, so its failure count never affects the new bytes.
    """
    connection.execute(_RESET, (profile_id, source_path, copy_index))
    if clear_attempts:
        connection.execute(_CLEAR_ATTEMPTS, (profile_id, source_path, copy_index))


def transition(
    connection: Connection,
    statement: str,
    params: tuple[object, ...],
) -> bool:
    """Run one conditional transition and commit it."""
    try:
        changed = connection.execute(statement, params).rowcount
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return changed > 0


def _result_sha256(result_json: bytes | str) -> str:
    """Return the SHA-256 of the exact stored result document."""
    raw = result_json.encode("utf-8") if isinstance(result_json, str) else result_json
    return hashlib.sha256(raw).hexdigest()


def _stamp(value: datetime) -> str:
    """Return an aware datetime as an ISO 8601 UTC string."""
    return value.astimezone(UTC).isoformat()


__all__ = [
    "count_passed",
    "ensure_pending",
    "fail_exhausted",
    "invalidate_passed",
    "passed_siblings",
    "reset_for_claim",
    "reset_pending",
    "transition",
]
