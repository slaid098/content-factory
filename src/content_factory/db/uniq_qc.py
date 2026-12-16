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

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from content_factory.db import generator_runs
from content_factory.db.uniq_attempts import (
    UniqAttempt,
    attempt_from_row,
    failed_attempt_count,
    list_attempts,
    record_attempt,
)
from content_factory.db.uniq_attempts import (
    attempt_similarity as _attempt_similarity,
)
from content_factory.db.uniq_attempts import (
    attempt_text as _attempt_text,
)
from content_factory.db.uniq_attempts import (
    write_attempt as _write_attempt,
)
from content_factory.db.uniq_claims import COMPLETED, RETRY
from content_factory.db.uniq_qc_sql import (
    _CHECKED_CLAIM,
    _CLAIM,
    _CLAIM_CLOSED,
    _CLAIM_COMPLETED,
    _DUE,
    _FAIL,
    _FAIL_CHECK,
    _LOCK_SOURCE_VERSION,
    _PASS,
    _READ,
    _RETRY,
)
from content_factory.db.uniq_qc_state import (
    count_passed,
    ensure_pending,
    fail_exhausted,
    invalidate_passed,
    passed_siblings,
    reset_for_claim,
    reset_pending,
)
from content_factory.db.uniq_qc_state import (
    transition as _transition,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from content_factory.schemas.database.port import Connection, Row

PENDING = "pending"
RUNNING = "running"
PASSED = "passed"
FAILED = "failed"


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
    check_results: str | None = None
    check_reason: str | None = None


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
        check_results=None if row["check_results"] is None else str(row["check_results"]),
        check_reason=None if row["check_reason"] is None else str(row["check_reason"]),
    )


_KEEP = object()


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
    check_results: object = _KEEP,
    check_reason: object = _KEEP,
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
            _pick(check_results, qc.check_results),
            _pick(check_reason, qc.check_reason),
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


def _record_attempt(
    connection: Connection,
    qc: UniqQc,
    attempt: int | None,
    *,
    status: str,
    reason: object,
    similarity_original: object,
    similarity_max_sibling: object,
    stamp: str,
    check_results: object = None,
    check_reason: object = None,
) -> None:
    """Write the optional attempt record of one copy."""
    if attempt is None:
        return
    _write_attempt(
        connection,
        profile_id=qc.profile_id,
        source_path=qc.source_path,
        copy_index=qc.copy_index,
        attempt=attempt,
        status=status,
        reason=_attempt_text(reason),
        similarity_original=_attempt_similarity(similarity_original),
        similarity_max_sibling=_attempt_similarity(similarity_max_sibling),
        stamp=stamp,
        check_results=_attempt_text(check_results),
        check_reason=_attempt_text(check_reason),
    )


def _resolve_source_sha(
    connection: Connection,
    qc: UniqQc,
    source_sha256: str | None,
) -> str | None:
    """Return the claim source hash, reading it when the caller omitted it."""
    if source_sha256 is not None:
        return source_sha256
    row = connection.execute(
        """
        SELECT source_sha256 FROM uniq_claims
        WHERE profile_id = ? AND source_path = ? AND copy_index = ?
        """,
        (qc.profile_id, qc.source_path, qc.copy_index),
    ).fetchone()
    return None if row is None else str(row["source_sha256"])


def _complete_pass(
    connection: Connection,
    qc: UniqQc,
    request: _PassRequest,
    *,
    status: object,
    reason: object,
    original: object,
    sibling: object,
    check_results: object = _KEEP,
    check_reason: object = _KEEP,
) -> bool:
    """Lock the source version and mark the leased row passed."""
    source_sha256 = _resolve_source_sha(connection, qc, request.source_sha256)
    _lock_source_version(connection, qc, source_sha256)
    return _complete_check(
        connection,
        qc,
        owner=request.owner,
        output_sha256=request.output_sha256,
        result_sha256=request.result_sha256,
        stamp=request.stamp,
        source_sha256=source_sha256,
        content_id_status=status,
        content_id_reason=reason,
        similarity_original=original,
        similarity_max_sibling=sibling,
        check_results=check_results,
        check_reason=check_reason,
    )


def _apply_pass(connection: Connection, qc: UniqQc, request: _PassRequest) -> bool:
    """Apply the whole pass transition inside the caller's transaction."""
    status, reason, original, sibling, check_results, check_reason = _resolved_fields(
        qc,
        content_id_status=request.content_id_status,
        content_id_reason=request.content_id_reason,
        similarity_original=request.similarity_original,
        similarity_max_sibling=request.similarity_max_sibling,
        check_results=request.check_results,
        check_reason=request.check_reason,
    )
    if not _complete_pass(
        connection,
        qc,
        request,
        status=status,
        reason=reason,
        original=original,
        sibling=sibling,
        check_results=check_results,
        check_reason=check_reason,
    ):
        return False
    if not _journal_checked_claim(
        connection,
        qc,
        run_id=request.run_id,
        file=request.file,
        stamp=request.stamp,
    ):
        return False
    if not _release_item(
        connection,
        run_id=request.run_id,
        profile=request.profile,
        file=request.file,
        source_path=request.source_path,
        release_status=request.release_status,
        frames=request.frames,
        stamp=request.stamp,
    ):
        return False
    _record_attempt(
        connection,
        qc,
        request.attempt,
        status=request.attempt_status,
        reason=reason,
        similarity_original=original,
        similarity_max_sibling=sibling,
        stamp=request.stamp,
        check_results=check_results,
        check_reason=check_reason,
    )
    return True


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
    check_results: object = _KEEP,
    check_reason: object = _KEEP,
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
    request = _PassRequest(
        owner=owner,
        output_sha256=output_sha256,
        result_sha256=result_sha256,
        run_id=run_id,
        profile=profile,
        file=file,
        source_path=source_path,
        release_status=release_status,
        frames=frames,
        source_sha256=source_sha256,
        content_id_status=content_id_status,
        content_id_reason=content_id_reason,
        similarity_original=similarity_original,
        similarity_max_sibling=similarity_max_sibling,
        check_results=check_results,
        check_reason=check_reason,
        attempt=attempt,
        attempt_status=attempt_status,
        stamp=stamp,
    )
    connection.begin()
    try:
        if not _apply_pass(connection, qc, request):
            connection.rollback()
            return False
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
    check_results: object = _KEEP,
    check_reason: object = _KEEP,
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
            _pick(check_results, qc.check_results),
            _pick(check_reason, qc.check_reason),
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


def _update_quality(
    connection: Connection,
    qc: UniqQc,
    request: _QualityRequest,
    *,
    status: object,
    reason: object,
    original: object,
    sibling: object,
    check_results: object = _KEEP,
    check_reason: object = _KEEP,
) -> bool:
    """Move the leased QC row to retry or failed."""
    changed = connection.execute(
        request.statement,
        (
            request.owner,
            request.stamp,
            request.reason,
            request.stamp,
            request.stamp,
            status,
            reason,
            original,
            sibling,
            check_results,
            check_reason,
            qc.profile_id,
            qc.source_path,
            qc.copy_index,
            request.owner,
        ),
    ).rowcount
    return changed > 0


def _settle_quality(connection: Connection, qc: UniqQc, request: _QualityRequest) -> bool:
    """Move the checked claim and its journal item after a quality rejection."""
    if not _claim_checked(
        connection,
        qc,
        request.claim_statement,
        request.claim_params,
        claim_run_id=request.claim_run_id,
        claim_item=request.claim_item,
    ):
        return False
    return _settle_item(
        connection,
        run_id=request.claim_run_id,
        profile=request.claim_profile,
        file=request.claim_item,
        source_path=request.claim_published_path,
        reason=request.reason,
        retry=request.retry,
        stamp=request.stamp,
    )


def _run_quality(connection: Connection, qc: UniqQc, request: _QualityRequest) -> bool:
    """Apply one retry or permanent quality rejection in a transaction."""
    status, reason, original, sibling, check_results, check_reason = _resolved_fields(
        qc,
        content_id_status=request.content_id_status,
        content_id_reason=request.content_id_reason,
        similarity_original=request.similarity_original,
        similarity_max_sibling=request.similarity_max_sibling,
        check_results=request.check_results,
        check_reason=request.check_reason,
    )
    connection.begin()
    try:
        if not _update_quality(
            connection,
            qc,
            request,
            status=status,
            reason=reason,
            original=original,
            sibling=sibling,
            check_results=check_results,
            check_reason=check_reason,
        ):
            connection.rollback()
            return False
        if not _settle_quality(connection, qc, request):
            connection.rollback()
            return False
        _record_attempt(
            connection,
            qc,
            request.attempt,
            status="failed",
            reason=request.reason,
            similarity_original=original,
            similarity_max_sibling=sibling,
            stamp=request.stamp,
            check_results=check_results,
            check_reason=check_reason,
        )
        connection.commit()
        return True
    except BaseException:
        connection.rollback()
        raise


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
    check_results: object = _KEEP,
    check_reason: object = _KEEP,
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
    request = _QualityRequest(
        statement=_RETRY,
        owner=owner,
        reason=reason,
        claim_run_id=claim_run_id,
        claim_profile=claim_profile,
        claim_item=claim_item,
        claim_published_path=claim_published_path,
        content_id_status=content_id_status,
        content_id_reason=content_id_reason,
        similarity_original=similarity_original,
        similarity_max_sibling=similarity_max_sibling,
        check_results=check_results,
        check_reason=check_reason,
        attempt=attempt,
        claim_statement=_CLAIM_COMPLETED,
        claim_params=(RETRY, reason, stamp, stamp),
        retry=True,
        stamp=stamp,
    )
    return _run_quality(connection, qc, request)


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
    check_results: object = _KEEP,
    check_reason: object = _KEEP,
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
            _pick(check_results, qc.check_results),
            _pick(check_reason, qc.check_reason),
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
    check_results: object = _KEEP,
    check_reason: object = _KEEP,
    attempt: int | None = None,
) -> bool:
    """Close a check permanently and stop its claim from an automatic retry.

    ``failed`` and ``source_failed`` claims are never selected by the producer
    queue; the item is closed as well. A re-imported source or an explicit
    reset is the only way back. A claim adopted to another ``run_id``/``item``
    rolls the whole transaction back and leaves the QC row for the next tick.
    """
    stamp = _stamp(now)
    request = _QualityRequest(
        statement=_FAIL,
        owner=owner,
        reason=reason,
        claim_run_id=claim_run_id,
        claim_profile=claim_profile,
        claim_item=claim_item,
        claim_published_path=claim_published_path,
        content_id_status=content_id_status,
        content_id_reason=content_id_reason,
        similarity_original=similarity_original,
        similarity_max_sibling=similarity_max_sibling,
        check_results=check_results,
        check_reason=check_reason,
        attempt=attempt,
        claim_statement=_CLAIM_CLOSED,
        claim_params=(claim_status, reason, stamp, stamp),
        retry=False,
        stamp=stamp,
    )
    return _run_quality(connection, qc, request)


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
