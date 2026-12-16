"""Compact attempt records of the uniq quality gate."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from content_factory.db.uniq_qc_sql import _FAILED_ATTEMPTS, _INSERT_ATTEMPT

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection, Row


@dataclass(frozen=True, slots=True)
class UniqAttempt:
    """One compact quality attempt record of a uniq copy."""

    profile_id: str
    source_path: str
    copy_index: int
    attempt: int
    status: str
    reason: str | None
    similarity_original: float | None
    similarity_max_sibling: float | None
    created_at: str
    check_results: str | None = None
    check_reason: str | None = None


def attempt_from_row(row: Row) -> UniqAttempt:
    """Build one attempt row from a database row."""
    return UniqAttempt(
        profile_id=str(row["profile_id"]),
        source_path=str(row["source_path"]),
        copy_index=int(row["copy_index"]),
        attempt=int(row["attempt"]),
        status=str(row["status"]),
        reason=None if row["reason"] is None else str(row["reason"]),
        similarity_original=(
            None if row["similarity_original"] is None else float(row["similarity_original"])
        ),
        similarity_max_sibling=(
            None if row["similarity_max_sibling"] is None else float(row["similarity_max_sibling"])
        ),
        created_at=str(row["created_at"]),
        check_results=None if row["check_results"] is None else str(row["check_results"]),
        check_reason=None if row["check_reason"] is None else str(row["check_reason"]),
    )


def write_attempt(
    connection: Connection,
    *,
    profile_id: str,
    source_path: str,
    copy_index: int,
    attempt: int,
    status: str,
    reason: str | None,
    similarity_original: float | None,
    similarity_max_sibling: float | None,
    stamp: str,
    check_results: str | None = None,
    check_reason: str | None = None,
) -> None:
    """Write or update one compact attempt record without committing."""
    connection.execute(
        _INSERT_ATTEMPT,
        (
            profile_id,
            source_path,
            copy_index,
            attempt,
            status,
            reason,
            similarity_original,
            similarity_max_sibling,
            check_results,
            check_reason,
            stamp,
        ),
    )


def record_attempt(
    connection: Connection,
    *,
    profile_id: str,
    source_path: str,
    copy_index: int,
    attempt: int,
    status: str,
    reason: str | None,
    similarity_original: float | None,
    similarity_max_sibling: float | None,
    now: datetime,
    check_results: str | None = None,
    check_reason: str | None = None,
) -> None:
    """Write or update one compact attempt record of a copy."""
    write_attempt(
        connection,
        profile_id=profile_id,
        source_path=source_path,
        copy_index=copy_index,
        attempt=attempt,
        status=status,
        reason=reason,
        similarity_original=similarity_original,
        similarity_max_sibling=similarity_max_sibling,
        stamp=_stamp(now),
        check_results=check_results,
        check_reason=check_reason,
    )
    connection.commit()


def list_attempts(
    connection: Connection,
    profile_id: str,
    source_path: str | None = None,
    copy_index: int | None = None,
) -> list[UniqAttempt]:
    """Return attempt records of a profile in source, copy and attempt order."""
    sql = (
        "SELECT profile_id, source_path, copy_index, attempt, status, reason, "
        "similarity_original, similarity_max_sibling, check_results, check_reason, "
        "created_at FROM uniq_attempts WHERE profile_id = ?"
    )
    params: list[object] = [profile_id]
    if source_path is not None:
        sql += " AND source_path = ?"
        params.append(source_path)
    if copy_index is not None:
        sql += " AND copy_index = ?"
        params.append(copy_index)
    sql += " ORDER BY source_path, copy_index, attempt"
    return [attempt_from_row(row) for row in connection.execute(sql, tuple(params)).fetchall()]


def failed_attempt_count(
    connection: Connection,
    profile_id: str,
    source_path: str,
    copy_index: int,
) -> int:
    """Return how many quality attempts of one copy were rejected."""
    row = connection.execute(_FAILED_ATTEMPTS, (profile_id, source_path, copy_index)).fetchone()
    return 0 if row is None else int(row[0])


def attempt_similarity(value: object) -> float | None:
    """Return a stored similarity as a float, ignoring non-numeric values."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def attempt_text(value: object) -> str | None:
    """Return a stored attempt reason only when it is a string."""
    return value if isinstance(value, str) else None


def _stamp(value: datetime) -> str:
    """Return an aware datetime as an ISO 8601 UTC string."""
    return value.astimezone(UTC).isoformat()


__all__ = [
    "UniqAttempt",
    "attempt_from_row",
    "attempt_similarity",
    "attempt_text",
    "failed_attempt_count",
    "list_attempts",
    "record_attempt",
    "write_attempt",
]
