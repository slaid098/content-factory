"""Independent QC queue of the uniq copies.

The table is keyed by the same ``(profile_id, source_path, copy_index)`` as a
``uniq_claims`` row. The producer creates or resets a ``pending`` row in the
same transaction that completes the claim, the QC worker claims it with a
conditional update and a lease, and only a ``passed`` row lets the journal item
leave ``qc_pending``. Every transition is a conditional ``UPDATE`` whose
rowcount is the single-writer guard, so an expired lease is reclaimed and a
stale owner cannot complete the check twice.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from content_factory.db import generator_runs
from content_factory.db.uniq_claims import COMPLETED, RETRY

if TYPE_CHECKING:
    from collections.abc import Sequence

    from content_factory.schemas.database.port import Connection, Row

PENDING = "pending"
RUNNING = "running"
PASSED = "passed"
FAILED = "failed"

_QC_COLUMNS = (
    "profile_id, source_path, copy_index, status, owner, lease_until, attempt, "
    "result_sha256, output_sha256, reason, checked_at, created_at, updated_at, "
    "content_id_status, content_id_reason, similarity_original, similarity_max_sibling"
)

_PENDING = """
INSERT INTO uniq_qc (
    profile_id, source_path, copy_index, status, owner, lease_until, attempt,
    result_sha256, output_sha256, reason, checked_at, created_at, updated_at
) VALUES (?, ?, ?, 'pending', '', ?, 0, ?, ?, NULL, NULL, ?, ?)
ON CONFLICT(profile_id, source_path, copy_index) DO UPDATE SET
    status = 'pending',
    owner = '',
    lease_until = excluded.lease_until,
    attempt = 0,
    result_sha256 = excluded.result_sha256,
    output_sha256 = excluded.output_sha256,
    reason = NULL,
    checked_at = NULL,
    content_id_status = NULL,
    content_id_reason = NULL,
    similarity_original = NULL,
    similarity_max_sibling = NULL,
    updated_at = excluded.updated_at
"""

_ENSURE_PENDING = """
INSERT INTO uniq_qc (
    profile_id, source_path, copy_index, status, owner, lease_until, attempt,
    result_sha256, output_sha256, reason, checked_at, created_at, updated_at
) VALUES (?, ?, ?, 'pending', '', ?, 0, ?, ?, NULL, NULL, ?, ?)
ON CONFLICT(profile_id, source_path, copy_index) DO NOTHING
"""

_DUE = """
SELECT q.*
FROM uniq_qc q
JOIN uniq_claims c
  ON c.profile_id = q.profile_id
 AND c.source_path = q.source_path
 AND c.copy_index = q.copy_index
WHERE c.status = 'completed'
  AND (
    q.status IN ('pending', 'retry')
    OR (q.status = 'running' AND q.lease_until < ?)
  )
{profiles}
ORDER BY q.updated_at, q.profile_id, q.source_path, q.copy_index
LIMIT ?
"""

_CLAIM = """
UPDATE uniq_qc
SET status = 'running', owner = ?, lease_until = ?,
    attempt = CASE WHEN attempt < 3 THEN attempt + 1 ELSE 3 END,
    reason = NULL, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND (
    status IN ('pending', 'retry')
    OR (status = 'running' AND lease_until < ?)
  )
"""

_PASS = """
UPDATE uniq_qc
SET status = 'passed', owner = ?, lease_until = ?, output_sha256 = ?,
    result_sha256 = ?, reason = NULL, checked_at = ?, updated_at = ?,
    content_id_status = ?, content_id_reason = ?, similarity_original = ?,
    similarity_max_sibling = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status = 'running' AND owner = ?
  AND (
      SELECT COUNT(*)
      FROM uniq_qc AS q
      JOIN uniq_claims AS c
        ON c.profile_id = q.profile_id
       AND c.source_path = q.source_path
       AND c.copy_index = q.copy_index
      WHERE c.profile_id = ?
        AND c.source_path = ?
        AND c.source_sha256 = ?
        AND q.status = 'passed'
        AND c.copy_index <> ?
  ) < 3
"""

_CHECKED_CLAIM = """
UPDATE uniq_claims
SET journaled = 1, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status = ? AND run_id = ? AND item = ?
"""

_RETRY = """
UPDATE uniq_qc
SET status = 'retry', owner = ?, lease_until = ?, reason = ?, checked_at = ?,
    updated_at = ?, content_id_status = ?, content_id_reason = ?,
    similarity_original = ?, similarity_max_sibling = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status = 'running' AND owner = ?
"""

_FAIL = """
UPDATE uniq_qc
SET status = 'failed', owner = ?, lease_until = ?, reason = ?, checked_at = ?,
    updated_at = ?, content_id_status = ?, content_id_reason = ?,
    similarity_original = ?, similarity_max_sibling = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status = 'running' AND owner = ?
"""

_FAIL_CHECK = _FAIL

_FAIL_EXHAUSTED = """
UPDATE uniq_qc
SET status = 'failed', owner = '', lease_until = ?, reason = ?, checked_at = ?,
    updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status IN ('pending', 'running', 'retry')
"""

_INVALIDATE = """
UPDATE uniq_qc
SET status = 'retry', owner = '', lease_until = ?, reason = ?, checked_at = ?,
    updated_at = ?, content_id_status = NULL, content_id_reason = NULL,
    similarity_original = NULL, similarity_max_sibling = NULL
WHERE profile_id = ? AND source_path = ? AND copy_index = ? AND status = 'passed'
"""

_RESET = """
DELETE FROM uniq_qc
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
"""

_CLEAR_ATTEMPTS = """
DELETE FROM uniq_attempts
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
"""

_CLAIM_COMPLETED = """
UPDATE uniq_claims
SET status = ?, error = ?, lease_until = ?, journaled = 0,
    published_path = NULL, published_result_path = NULL, output_sha256 = NULL,
    result_json = NULL, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ? AND status = ?
  AND run_id = ? AND item = ?
"""

_CLAIM_CLOSED = """
UPDATE uniq_claims
SET status = ?, error = ?, lease_until = ?, journaled = 1, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ? AND status = ?
  AND run_id = ? AND item = ?
"""

_READ = f"""
SELECT {_QC_COLUMNS} FROM uniq_qc
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
"""


@dataclass(frozen=True, slots=True)
class UniqQc:
    """One row of the independent QC queue."""

    profile_id: str
    source_path: str
    copy_index: int
    status: str
    owner: str
    lease_until: str
    attempt: int
    result_sha256: str | None
    output_sha256: str | None
    reason: str | None
    checked_at: str | None
    created_at: str
    updated_at: str
    content_id_status: str | None = None
    content_id_reason: str | None = None
    similarity_original: float | None = None
    similarity_max_sibling: float | None = None


def qc_from_row(row: Row) -> UniqQc:
    """Build one QC row from a database row."""
    return UniqQc(
        profile_id=str(row["profile_id"]),
        source_path=str(row["source_path"]),
        copy_index=int(row["copy_index"]),
        status=str(row["status"]),
        owner=str(row["owner"]),
        lease_until=str(row["lease_until"]),
        attempt=int(row["attempt"]),
        result_sha256=None if row["result_sha256"] is None else str(row["result_sha256"]),
        output_sha256=None if row["output_sha256"] is None else str(row["output_sha256"]),
        reason=None if row["reason"] is None else str(row["reason"]),
        checked_at=None if row["checked_at"] is None else str(row["checked_at"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        content_id_status=(
            None if row["content_id_status"] is None else str(row["content_id_status"])
        ),
        content_id_reason=(
            None if row["content_id_reason"] is None else str(row["content_id_reason"])
        ),
        similarity_original=(
            None if row["similarity_original"] is None else float(row["similarity_original"])
        ),
        similarity_max_sibling=(
            None if row["similarity_max_sibling"] is None else float(row["similarity_max_sibling"])
        ),
    )


_KEEP = object()

_INSERT_ATTEMPT = """
INSERT INTO uniq_attempts (
    profile_id, source_path, copy_index, attempt, status, reason,
    similarity_original, similarity_max_sibling, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(profile_id, source_path, copy_index, attempt) DO UPDATE SET
    status = excluded.status,
    reason = excluded.reason,
    similarity_original = excluded.similarity_original,
    similarity_max_sibling = excluded.similarity_max_sibling,
    created_at = excluded.created_at
"""

_FAILED_ATTEMPTS = """
SELECT COUNT(*) FROM uniq_attempts
WHERE profile_id = ? AND source_path = ? AND copy_index = ? AND status = 'failed'
"""

_PASSED_COUNT = """
SELECT COUNT(*) FROM uniq_qc q
JOIN uniq_claims c
  ON c.profile_id = q.profile_id
 AND c.source_path = q.source_path
 AND c.copy_index = q.copy_index
WHERE c.profile_id = ? AND c.source_path = ? AND c.source_sha256 = ?
  AND q.status = 'passed'
"""

_PASSED_COUNT_EXCLUDING = _PASSED_COUNT + "  AND c.copy_index <> ?\n"

_PASSED_SIBLINGS = """
SELECT c.published_path
FROM uniq_qc q
JOIN uniq_claims c
  ON c.profile_id = q.profile_id
 AND c.source_path = q.source_path
 AND c.copy_index = q.copy_index
WHERE c.profile_id = ? AND c.source_path = ? AND c.source_sha256 = ?
  AND q.status = 'passed' AND c.published_path IS NOT NULL
  AND c.copy_index <> ?
ORDER BY c.copy_index
"""

_LOCK_SOURCE_VERSION = """
SELECT 1 FROM uniq_claims
WHERE profile_id = ? AND source_path = ? AND source_sha256 = ?
ORDER BY copy_index
{lock}
"""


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
    )


def _write_attempt(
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
) -> None:
    """Write or update one compact attempt record of a copy."""
    _write_attempt(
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
        "similarity_original, similarity_max_sibling, created_at FROM uniq_attempts "
        "WHERE profile_id = ?"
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


def read_qc(
    connection: Connection,
    profile_id: str,
    source_path: str,
    copy_index: int,
) -> UniqQc | None:
    """Return one QC row by its logical key, or ``None``."""
    row = connection.execute(_READ, (profile_id, source_path, copy_index)).fetchone()
    return None if row is None else qc_from_row(row)


def claim_due(
    connection: Connection,
    *,
    owner: str,
    now: datetime,
    lease_seconds: int,
    profiles: Sequence[str] | None = None,
    limit: int = 50,
) -> list[UniqQc]:
    """Claim due checks of *profiles* with a fresh lease.

    Only a pending row, a retry row or a running row with an expired lease is
    claimable, and only when its claim is still completed. Two workers that
    read the same row cannot both update it: the conditional ``UPDATE`` and its
    rowcount decide the single writer.

    Args:
        connection: Open connection to the operational database.
        owner: Identifier of this QC worker.
        now: Current aware UTC time.
        lease_seconds: How long the claimed rows belong to *owner*.
        profiles: Restrict the queue to these profile ids, or ``None``.
        limit: Maximum number of rows to claim.

    Returns:
        The claimed rows in queue order.
    """
    stamp = _stamp(now)
    lease_until = _stamp(now + timedelta(seconds=lease_seconds))
    rows = _due_rows(connection, stamp, profiles, limit)
    if not rows:
        return []
    claimed: list[UniqQc] = []
    try:
        for qc in rows:
            changed = connection.execute(
                _CLAIM,
                (
                    owner,
                    lease_until,
                    stamp,
                    qc.profile_id,
                    qc.source_path,
                    qc.copy_index,
                    stamp,
                ),
            ).rowcount
            if changed:
                claimed.append(
                    replace(
                        qc,
                        status=RUNNING,
                        owner=owner,
                        lease_until=lease_until,
                        attempt=min(qc.attempt + 1, 3),
                        reason=None,
                        updated_at=stamp,
                    )
                )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return claimed


def _release_item(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    source_path: str,
    release_status: str,
    frames: int | None,
    stamp: str,
) -> bool:
    """Create the journal item if needed and release it to the next queue."""
    generator_runs.mark_qc_pending(
        connection,
        run_id=run_id,
        profile=profile,
        file=file,
        source_path=source_path,
        frames=frames,
        attempt=None,
        now=stamp,
    )
    return generator_runs.release_qc(
        connection,
        run_id=run_id,
        profile=profile,
        file=file,
        status=release_status,
        source_path=source_path,
        frames=frames,
        now=stamp,
    )


def _lock_source_version(
    connection: Connection,
    qc: UniqQc,
    source_sha256: str | None,
) -> None:
    """Serialize copy-limit checks of one source version on PostgreSQL.

    SQLite already serializes writers with ``BEGIN IMMEDIATE``; PostgreSQL
    runs ``pass_qc`` at READ COMMITTED, so a plain ``COUNT(*) < 3`` can let two
    concurrent passes both see two accepted copies. Locking every claim row of
    the same source version in a stable order makes the second pass wait for
    the first commit and recount under a fresh statement snapshot.
    """
    if connection.dialect != "postgres":
        return
    connection.execute(
        _LOCK_SOURCE_VERSION.format(lock="FOR UPDATE"),
        (qc.profile_id, qc.source_path, source_sha256),
    ).fetchall()


def _complete_check(
    connection: Connection,
    qc: UniqQc,
    *,
    owner: str,
    output_sha256: str,
    result_sha256: str,
    stamp: str,
    source_sha256: str | None,
    content_id_status: object = _KEEP,
    content_id_reason: object = _KEEP,
    similarity_original: object = _KEEP,
    similarity_max_sibling: object = _KEEP,
) -> bool:
    """Move the leased QC row to ``passed`` with the checked hashes."""
    changed = connection.execute(
        _PASS,
        (
            owner,
            stamp,
            output_sha256,
            result_sha256,
            stamp,
            stamp,
            _pick(content_id_status, qc.content_id_status),
            _pick(content_id_reason, qc.content_id_reason),
            _pick(similarity_original, qc.similarity_original),
            _pick(similarity_max_sibling, qc.similarity_max_sibling),
            qc.profile_id,
            qc.source_path,
            qc.copy_index,
            owner,
            qc.profile_id,
            qc.source_path,
            source_sha256,
            qc.copy_index,
        ),
    ).rowcount
    return changed > 0


def _journal_checked_claim(
    connection: Connection,
    qc: UniqQc,
    *,
    run_id: str,
    file: str,
    stamp: str,
) -> bool:
    """Mark the checked claim journaled unless a producer adopted another item.

    A crash between the claim completion and its journal leaves the claim
    completed with ``journaled = 0``. A producer tick may adopt it and move the
    row to a new ``run_id``/``item`` while QC still checks the old one. Releasing
    the stale item would leave the adopted ``qc_pending`` item unreachable, so
    the conditional update refuses that change and the check is retried against
    the current journal item.
    """
    changed = connection.execute(
        _CHECKED_CLAIM,
        (
            stamp,
            qc.profile_id,
            qc.source_path,
            qc.copy_index,
            COMPLETED,
            run_id,
            file,
        ),
    ).rowcount
    return changed > 0


def _attempt_similarity(value: object) -> float | None:
    """Return a stored similarity as a float, ignoring non-numeric values."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _attempt_text(value: object) -> str | None:
    """Return a stored attempt reason only when it is a string."""
    return value if isinstance(value, str) else None


def pass_qc(
    connection: Connection,
    qc: UniqQc,
    *,
    owner: str,
    output_sha256: str,
    result_sha256: str,
    run_id: str,
    profile: str,
    file: str,
    source_path: str,
    release_status: str,
    frames: int | None,
    now: datetime,
    source_sha256: str | None = None,
    content_id_status: object = _KEEP,
    content_id_reason: object = _KEEP,
    similarity_original: object = _KEEP,
    similarity_max_sibling: object = _KEEP,
    attempt: int | None = None,
    attempt_status: str = "passed",
) -> bool:
    """Mark the check passed and release its item in one transaction.

    The item is created idempotently when the producer crashed before writing
    the journal row. An item that is already downstream keeps its state, so a
    repeated pass never rewinds the workflow. The transaction also marks the
    checked claim journaled: adoption can no longer move the claim to another
    item after the QC pass, which would strand the new ``qc_pending`` row.

    Returns:
        ``False`` when another worker owns the row, the checked claim moved to
        an adopted item, or the release failed. The caller requeues the check.
    """
    stamp = _stamp(now)
    resolved_reason = _pick(content_id_reason, qc.content_id_reason)
    resolved_original = _pick(similarity_original, qc.similarity_original)
    resolved_sibling = _pick(similarity_max_sibling, qc.similarity_max_sibling)
    connection.begin()
    try:
        if source_sha256 is None:
            row = connection.execute(
                """
                SELECT source_sha256 FROM uniq_claims
                WHERE profile_id = ? AND source_path = ? AND copy_index = ?
                """,
                (qc.profile_id, qc.source_path, qc.copy_index),
            ).fetchone()
            source_sha256 = None if row is None else str(row["source_sha256"])
        _lock_source_version(connection, qc, source_sha256)
        if not _complete_check(
            connection,
            qc,
            owner=owner,
            output_sha256=output_sha256,
            result_sha256=result_sha256,
            stamp=stamp,
            source_sha256=source_sha256,
            content_id_status=content_id_status,
            content_id_reason=content_id_reason,
            similarity_original=similarity_original,
            similarity_max_sibling=similarity_max_sibling,
        ):
            connection.rollback()
            return False
        if not _journal_checked_claim(
            connection,
            qc,
            run_id=run_id,
            file=file,
            stamp=stamp,
        ):
            connection.rollback()
            return False
        if not _release_item(
            connection,
            run_id=run_id,
            profile=profile,
            file=file,
            source_path=source_path,
            release_status=release_status,
            frames=frames,
            stamp=stamp,
        ):
            connection.rollback()
            return False
        if attempt is not None:
            _write_attempt(
                connection,
                profile_id=qc.profile_id,
                source_path=qc.source_path,
                copy_index=qc.copy_index,
                attempt=attempt,
                status=attempt_status,
                reason=_attempt_text(resolved_reason),
                similarity_original=_attempt_similarity(resolved_original),
                similarity_max_sibling=_attempt_similarity(resolved_sibling),
                stamp=stamp,
            )
        connection.commit()
        return True
    except BaseException:
        connection.rollback()
        raise


def retry_check(
    connection: Connection,
    qc: UniqQc,
    *,
    owner: str,
    reason: str,
    now: datetime,
    content_id_status: object = _KEEP,
    content_id_reason: object = _KEEP,
    similarity_original: object = _KEEP,
    similarity_max_sibling: object = _KEEP,
) -> bool:
    """Return a transiently failed check to the queue of the same artifact."""
    return _transition(
        connection,
        _RETRY,
        (
            owner,
            _stamp(now),
            reason,
            _stamp(now),
            _stamp(now),
            _pick(content_id_status, qc.content_id_status),
            _pick(content_id_reason, qc.content_id_reason),
            _pick(similarity_original, qc.similarity_original),
            _pick(similarity_max_sibling, qc.similarity_max_sibling),
            qc.profile_id,
            qc.source_path,
            qc.copy_index,
            owner,
        ),
    )


def _claim_checked(
    connection: Connection,
    qc: UniqQc,
    statement: str,
    params: tuple[object, ...],
    *,
    claim_run_id: str,
    claim_item: str,
) -> bool:
    """Apply a claim transition only to the item the check actually read.

    A producer tick may adopt a completed claim after a crash and move its
    ``run_id``/``item``. The old journal item must not be touched then; the
    mismatch rolls the whole QC transaction back so the next tick re-reads the
    adopted claim.
    """
    changed = connection.execute(
        statement,
        (
            *params,
            qc.profile_id,
            qc.source_path,
            qc.copy_index,
            COMPLETED,
            claim_run_id,
            claim_item,
        ),
    ).rowcount
    return changed > 0


def _settle_item(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    source_path: str,
    reason: str,
    retry: bool,
    stamp: str,
) -> bool:
    """Create the checked journal item and move it to ``retry`` or ``failed``.

    The producer may crash after adopting the claim but before its journal
    hook, so the row can still be missing. Creating it first also protects the
    decision from a late ``qc_pending`` hook: that hook never downgrades a
    ``retry`` or ``failed`` row.
    """
    generator_runs.mark_qc_pending(
        connection,
        run_id=run_id,
        profile=profile,
        file=file,
        source_path=source_path,
        frames=None,
        now=stamp,
    )
    transition = generator_runs.retry_qc_item if retry else generator_runs.fail_qc_item
    return transition(
        connection,
        run_id=run_id,
        profile=profile,
        file=file,
        error=reason,
        now=stamp,
    )


def retry_quality(
    connection: Connection,
    qc: UniqQc,
    *,
    owner: str,
    claim_run_id: str,
    claim_profile: str,
    claim_item: str,
    claim_published_path: str,
    reason: str,
    now: datetime,
    content_id_status: object = _KEEP,
    content_id_reason: object = _KEEP,
    similarity_original: object = _KEEP,
    similarity_max_sibling: object = _KEEP,
    attempt: int | None = None,
) -> bool:
    """Retry a poor copy: QC, claim and the old item move to ``retry`` together.

    The producer starts a new engine attempt on the next uniq tick. ``use_count``
    is not rolled back here: the copy index stays the same, and the next
    completion of the same claim accepts the already counted version. A claim
    adopted to another ``run_id``/``item`` rolls the whole transaction back and
    leaves the QC row for the next tick.
    """
    stamp = _stamp(now)
    resolved_status = _pick(content_id_status, qc.content_id_status)
    resolved_reason = _pick(content_id_reason, qc.content_id_reason)
    resolved_original = _pick(similarity_original, qc.similarity_original)
    resolved_sibling = _pick(similarity_max_sibling, qc.similarity_max_sibling)
    connection.begin()
    try:
        changed = connection.execute(
            _RETRY,
            (
                owner,
                stamp,
                reason,
                stamp,
                stamp,
                resolved_status,
                resolved_reason,
                resolved_original,
                resolved_sibling,
                qc.profile_id,
                qc.source_path,
                qc.copy_index,
                owner,
            ),
        ).rowcount
        if changed == 0:
            connection.rollback()
            return False
        if not _claim_checked(
            connection,
            qc,
            _CLAIM_COMPLETED,
            (RETRY, reason, stamp, stamp),
            claim_run_id=claim_run_id,
            claim_item=claim_item,
        ):
            connection.rollback()
            return False
        if not _settle_item(
            connection,
            run_id=claim_run_id,
            profile=claim_profile,
            file=claim_item,
            source_path=claim_published_path,
            reason=reason,
            retry=True,
            stamp=stamp,
        ):
            connection.rollback()
            return False
        if attempt is not None:
            _write_attempt(
                connection,
                profile_id=qc.profile_id,
                source_path=qc.source_path,
                copy_index=qc.copy_index,
                attempt=attempt,
                status="failed",
                reason=reason,
                similarity_original=_attempt_similarity(resolved_original),
                similarity_max_sibling=_attempt_similarity(resolved_sibling),
                stamp=stamp,
            )
        connection.commit()
        return True
    except BaseException:
        connection.rollback()
        raise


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
            profile_id,
            source_path,
            copy_index,
        ),
    ).rowcount
    return changed > 0


def fail_check(
    connection: Connection,
    qc: UniqQc,
    *,
    owner: str,
    reason: str,
    now: datetime,
    content_id_status: object = _KEEP,
    content_id_reason: object = _KEEP,
    similarity_original: object = _KEEP,
    similarity_max_sibling: object = _KEEP,
) -> bool:
    """Close a check whose producer claim is already terminal."""
    return _transition(
        connection,
        _FAIL_CHECK,
        (
            owner,
            _stamp(now),
            reason,
            _stamp(now),
            _stamp(now),
            _pick(content_id_status, qc.content_id_status),
            _pick(content_id_reason, qc.content_id_reason),
            _pick(similarity_original, qc.similarity_original),
            _pick(similarity_max_sibling, qc.similarity_max_sibling),
            qc.profile_id,
            qc.source_path,
            qc.copy_index,
            owner,
        ),
    )


def fail_qc(
    connection: Connection,
    qc: UniqQc,
    *,
    owner: str,
    claim_run_id: str,
    claim_profile: str,
    claim_item: str,
    claim_published_path: str,
    claim_status: str,
    reason: str,
    now: datetime,
    content_id_status: object = _KEEP,
    content_id_reason: object = _KEEP,
    similarity_original: object = _KEEP,
    similarity_max_sibling: object = _KEEP,
    attempt: int | None = None,
) -> bool:
    """Close a check permanently and stop its claim from an automatic retry.

    ``failed`` and ``source_failed`` claims are never selected by the producer
    queue; the item is closed as well. A re-imported source or an explicit
    reset is the only way back. A claim adopted to another ``run_id``/``item``
    rolls the whole transaction back and leaves the QC row for the next tick.
    """
    stamp = _stamp(now)
    resolved_status = _pick(content_id_status, qc.content_id_status)
    resolved_reason = _pick(content_id_reason, qc.content_id_reason)
    resolved_original = _pick(similarity_original, qc.similarity_original)
    resolved_sibling = _pick(similarity_max_sibling, qc.similarity_max_sibling)
    connection.begin()
    try:
        changed = connection.execute(
            _FAIL,
            (
                owner,
                stamp,
                reason,
                stamp,
                stamp,
                resolved_status,
                resolved_reason,
                resolved_original,
                resolved_sibling,
                qc.profile_id,
                qc.source_path,
                qc.copy_index,
                owner,
            ),
        ).rowcount
        if changed == 0:
            connection.rollback()
            return False
        if not _claim_checked(
            connection,
            qc,
            _CLAIM_CLOSED,
            (claim_status, reason, stamp, stamp),
            claim_run_id=claim_run_id,
            claim_item=claim_item,
        ):
            connection.rollback()
            return False
        if not _settle_item(
            connection,
            run_id=claim_run_id,
            profile=claim_profile,
            file=claim_item,
            source_path=claim_published_path,
            reason=reason,
            retry=False,
            stamp=stamp,
        ):
            connection.rollback()
            return False
        if attempt is not None:
            _write_attempt(
                connection,
                profile_id=qc.profile_id,
                source_path=qc.source_path,
                copy_index=qc.copy_index,
                attempt=attempt,
                status="failed",
                reason=reason,
                similarity_original=_attempt_similarity(resolved_original),
                similarity_max_sibling=_attempt_similarity(resolved_sibling),
                stamp=stamp,
            )
        connection.commit()
        return True
    except BaseException:
        connection.rollback()
        raise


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
    return _transition(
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


def _due_rows(
    connection: Connection,
    stamp: str,
    profiles: Sequence[str] | None,
    limit: int,
) -> list[UniqQc]:
    """Return the due rows restricted to *profiles*."""
    params: tuple[object, ...]
    if profiles is None:
        sql, params = _DUE.format(profiles=""), (stamp, limit)
    else:
        placeholders = ", ".join("?" for _ in profiles)
        sql = _DUE.format(profiles=f"  AND q.profile_id IN ({placeholders})\n")
        params = (stamp, *profiles, limit)
    return [qc_from_row(row) for row in connection.execute(sql, params).fetchall()]


def _transition(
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


def _pick(value: object, fallback: object) -> object:
    """Return *value* unless the caller left the previous field untouched."""
    return fallback if value is _KEEP else value


def _stamp(value: datetime) -> str:
    """Return an aware datetime as an ISO 8601 UTC string."""
    return value.astimezone(UTC).isoformat()


__all__ = [
    "FAILED",
    "PASSED",
    "PENDING",
    "RETRY",
    "RUNNING",
    "UniqAttempt",
    "UniqQc",
    "attempt_from_row",
    "claim_due",
    "count_passed",
    "ensure_pending",
    "fail_check",
    "fail_exhausted",
    "fail_qc",
    "failed_attempt_count",
    "invalidate_passed",
    "list_attempts",
    "pass_qc",
    "passed_siblings",
    "qc_from_row",
    "read_qc",
    "record_attempt",
    "reset_for_claim",
    "reset_pending",
    "retry_check",
    "retry_quality",
]
