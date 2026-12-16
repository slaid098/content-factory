"""Claims and cursors of the independent uniq producer.

One claim is one logical copy of one profile source. The primary key
``(profile_id, source_path, copy_index)`` is the race guard: two producers that
read the same cursor cannot both insert the same claim, and the loser moves on
to the next source. A lease lets a crashed producer be taken over after its
lease expires, while an unfinished completed claim stays adoptable until its
output is journaled.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from content_factory.db import generator_runs, uniq_qc
from content_factory.db.errors import IntegrityError
from content_factory.db.sources import get_source, list_next_sources, mark_used_if
from content_factory.db.uniq_claims import (
    _CLAIM_COLUMNS,
    COMPLETED,
    FAILED,
    RETRY,
    RUNNING,
    SOURCE_FAILED,
    UniqClaim,
    _reuse_args,
    _reused_claim,
    claim_from_row,
    count_active_claims,
    count_resumable_claims,
    list_claims,
    read_claim,
    read_claim_by_item,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from content_factory.db.connection import Connection
    from content_factory.schemas.generator.uniqueizer import SourceItem

_INSERT = """
INSERT INTO uniq_claims (
    language, profile_id, source_path, copy_index, source_sha256, attempt, status,
    item, run_id, attempt_dir, previous_attempt_dir, published_path,
    published_result_path, output_sha256, result_json, error, owner, lease_until,
    journaled, created_at, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, NULL, NULL, ?, ?, 0, ?, ?)
"""

_ADOPT = """
UPDATE uniq_claims
SET item = ?, run_id = ?, owner = ?, lease_until = ?, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status = ? AND journaled = 0 AND lease_until < ?
"""

_RESUME = """
UPDATE uniq_claims
SET attempt = ?, status = ?, item = ?, run_id = ?, attempt_dir = ?,
    previous_attempt_dir = ?, owner = ?, lease_until = ?, error = NULL,
    journaled = 0, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status IN (?, ?) AND (status = ? OR lease_until < ?)
"""

_COMPLETE = """
UPDATE uniq_claims
SET status = ?, output_sha256 = ?, result_json = ?, published_path = ?,
    published_result_path = ?, error = NULL, lease_until = ?, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status IN (?, ?) AND owner = ?
"""

_JOURNALED = """
UPDATE uniq_claims SET journaled = 1, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ? AND status = ?
"""

_RELEASE = """
UPDATE uniq_claims SET status = ?, error = ?, lease_until = ?, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ? AND status = ?
  AND owner = ?
"""

_REUSE = """
UPDATE uniq_claims
SET language = ?, source_sha256 = ?, attempt = ?, status = ?, item = ?,
    run_id = ?, attempt_dir = ?, previous_attempt_dir = NULL,
    published_path = NULL, published_result_path = NULL, output_sha256 = NULL,
    result_json = NULL, error = NULL, owner = ?, lease_until = ?,
    journaled = 0, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status = ? AND source_sha256 = ?
"""

_FAIL = """
UPDATE uniq_claims SET status = ?, error = ?, lease_until = ?, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND status IN (?, ?, ?) AND owner = ?
"""

_RESUMABLE = """
SELECT {columns} FROM uniq_claims
WHERE language = ? AND profile_id = ? AND status IN (?, ?)
  AND (status = ? OR lease_until < ?)
ORDER BY updated_at, source_path, copy_index
LIMIT ? OFFSET ?
"""

_CLOSE_EXHAUSTED = """
UPDATE uniq_claims
SET status = ?, error = ?, lease_until = ?, journaled = 1, updated_at = ?
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
  AND source_sha256 = ?
  AND (status = ? OR (status IN (?, ?) AND lease_until < ?))
"""

_UNFINISHED = """
SELECT {columns} FROM uniq_claims
WHERE language = ? AND profile_id = ? AND status = ? AND journaled = 0
  AND lease_until < ?
ORDER BY updated_at, source_path, copy_index
LIMIT ?
"""

_ITEM_OWNED = """
SELECT source_path, copy_index FROM uniq_claims
WHERE profile_id = ? AND run_id = ? AND item = ?
"""

_INSERT_CURSOR = """
INSERT INTO uniq_cursors (language, profile_id, last_path, updated_at)
VALUES (?, ?, ?, ?)
ON CONFLICT(language, profile_id) DO UPDATE SET
    last_path = excluded.last_path,
    updated_at = excluded.updated_at
"""

_SCAN_LIMIT = 50
_COMPLETION_GRACE_SECONDS = 60
_EXHAUSTED_ERROR = "источник uniq исчерпан: лимит копий достигнут или копия закрыта терминально"
_HANDLED_ITEM_STATUSES = (
    *generator_runs.GENERATION_DONE_STATUSES,
    generator_runs.QC_PENDING,
    generator_runs.ITEM_FAILED,
)


def claim_next(
    connection: Connection,
    *,
    language: str,
    profile_id: str,
    owner: str,
    now: datetime,
    lease_seconds: int,
    item: str,
    run_id: str,
    attempt_root: Path,
    exclude_sources: frozenset[str] = frozenset(),
) -> UniqClaim | None:
    """Claim one source copy for *profile_id* or return ``None``.

    Unfinished completed claims are adopted first, then expired or retried
    claims are taken over with the next attempt, and only then a new source is
    selected after the uniq cursor. The cursor wraps to the beginning after the
    last source, so a new copy of an old source gets the next copy index.

    Args:
        connection: Open connection to the operational database.
        language: Validated language code of the profile.
        profile_id: Profile identifier such as ``dating/profile_1``.
        owner: Identifier of this producer process.
        now: Current aware UTC time.
        lease_seconds: How long a running claim belongs to *owner*.
        item: Item name of the current planned artifact.
        run_id: Current producer run id.
        attempt_root: Directory that receives per-attempt subdirectories.
        exclude_sources: Sources already handled by this producer pass.

    Returns:
        The claimed copy, or ``None`` when no source is available.
    """
    stamp = _stamp(now)
    lease_until = _stamp(now + timedelta(seconds=lease_seconds))
    claim = _take_adoptable(
        connection,
        language=language,
        profile_id=profile_id,
        owner=owner,
        now=now,
        stamp=stamp,
        lease_until=lease_until,
        item=item,
        run_id=run_id,
        exclude_sources=exclude_sources,
    )
    if claim is not None:
        return claim
    claim = _take_resumable(
        connection,
        language=language,
        profile_id=profile_id,
        owner=owner,
        now=now,
        stamp=stamp,
        lease_until=lease_until,
        item=item,
        run_id=run_id,
        attempt_root=attempt_root,
        exclude_sources=exclude_sources,
    )
    if claim is not None:
        return claim
    return _new_source(
        connection,
        language=language,
        profile_id=profile_id,
        owner=owner,
        stamp=stamp,
        lease_until=lease_until,
        item=item,
        run_id=run_id,
        attempt_root=attempt_root,
        exclude_sources=exclude_sources,
    )


def _take_adoptable(
    connection: Connection,
    *,
    language: str,
    profile_id: str,
    owner: str,
    now: datetime,
    stamp: str,
    lease_until: str,
    item: str,
    run_id: str,
    exclude_sources: frozenset[str],
) -> UniqClaim | None:
    """Adopt the oldest finished claim whose journal entry is still missing."""
    exclude = exclude_sources
    while True:
        claim = _adoptable(connection, language, profile_id, exclude, now)
        if claim is None:
            return None
        if _already_journaled(connection, claim, now):
            exclude = exclude | {claim.source_path}
            continue
        if _source_exhausted(
            connection,
            profile_id=profile_id,
            source_path=claim.source_path,
            source_sha256=claim.source_sha256,
        ):
            _close_exhausted_claim(connection, claim, now=now, stamp=stamp)
            exclude = exclude | {claim.source_path}
            continue
        key = (claim.source_path, claim.copy_index)
        if _item_owned(connection, profile_id, run_id, item, exclude=key):
            return None
        return _adopt_claim(
            connection,
            claim,
            item=item,
            run_id=run_id,
            owner=owner,
            stamp=stamp,
            lease_until=lease_until,
        )


def _adopt_claim(
    connection: Connection,
    claim: UniqClaim,
    *,
    item: str,
    run_id: str,
    owner: str,
    stamp: str,
    lease_until: str,
) -> UniqClaim | None:
    """Take a completed claim for journaling under a fresh lease."""
    try:
        changed = connection.execute(
            _ADOPT,
            (
                item,
                run_id,
                owner,
                lease_until,
                stamp,
                claim.profile_id,
                claim.source_path,
                claim.copy_index,
                COMPLETED,
                stamp,
            ),
        ).rowcount
    except IntegrityError:
        connection.rollback()
        return None
    if changed == 0:
        connection.rollback()
        return None
    connection.commit()
    return replace(
        claim,
        item=item,
        run_id=run_id,
        owner=owner,
        lease_until=lease_until,
        updated_at=stamp,
    )


def _take_resumable(
    connection: Connection,
    *,
    language: str,
    profile_id: str,
    owner: str,
    now: datetime,
    stamp: str,
    lease_until: str,
    item: str,
    run_id: str,
    attempt_root: Path,
    exclude_sources: frozenset[str],
) -> UniqClaim | None:
    """Take over an expired running claim or a retry claim."""
    claim = _resumable(connection, language, profile_id, exclude_sources, now)
    if claim is None:
        return None
    key = (claim.source_path, claim.copy_index)
    if _item_owned(connection, profile_id, run_id, item, exclude=key):
        return None
    return _resume_claim(
        connection,
        claim,
        item=item,
        run_id=run_id,
        owner=owner,
        now=now,
        stamp=stamp,
        lease_until=lease_until,
        attempt_root=attempt_root,
    )


def _resume_claim(
    connection: Connection,
    claim: UniqClaim,
    *,
    item: str,
    run_id: str,
    owner: str,
    now: datetime,
    stamp: str,
    lease_until: str,
    attempt_root: Path,
) -> UniqClaim | None:
    """Start the next attempt of an expired or retried claim."""
    if _source_exhausted(
        connection,
        profile_id=claim.profile_id,
        source_path=claim.source_path,
        source_sha256=claim.source_sha256,
    ):
        _close_exhausted_claim(connection, claim, now=now, stamp=stamp)
        return None
    attempt = min(claim.attempt + 1, 3)
    attempt_dir = _attempt_dir(attempt_root, attempt)
    try:
        changed = connection.execute(
            _RESUME,
            (
                attempt,
                RUNNING,
                item,
                run_id,
                str(attempt_dir),
                claim.attempt_dir,
                owner,
                lease_until,
                stamp,
                claim.profile_id,
                claim.source_path,
                claim.copy_index,
                RUNNING,
                RETRY,
                RETRY,
                stamp,
            ),
        ).rowcount
    except IntegrityError:
        connection.rollback()
        return None
    if changed == 0:
        connection.rollback()
        return None
    connection.commit()
    return replace(
        claim,
        attempt=attempt,
        status=RUNNING,
        item=item,
        run_id=run_id,
        attempt_dir=str(attempt_dir),
        previous_attempt_dir=claim.attempt_dir,
        owner=owner,
        lease_until=lease_until,
        error=None,
        journaled=False,
        updated_at=stamp,
    )


def _complete_locked(
    connection: Connection,
    claim: UniqClaim,
    *,
    output_sha256: str,
    result_json: str,
    published_path: Path,
    published_result_path: Path,
    lease_until: str,
    stamp: str,
    now: datetime,
) -> bool:
    """Apply the completion updates inside the caller's transaction."""
    changed = connection.execute(
        _COMPLETE,
        (
            COMPLETED,
            output_sha256,
            result_json,
            str(published_path),
            str(published_result_path),
            lease_until,
            stamp,
            claim.profile_id,
            claim.source_path,
            claim.copy_index,
            RUNNING,
            RETRY,
            claim.owner,
        ),
    ).rowcount
    if changed == 0:
        return False
    used = mark_used_if(
        connection,
        claim.source_path,
        claim.source_sha256,
        claim.copy_index - 1,
        stamp,
    )
    if used == 0 and not _already_counted(connection, claim):
        return False
    _set_uniq_cursor(
        connection,
        claim.language,
        claim.profile_id,
        claim.source_path,
        stamp,
    )
    uniq_qc.reset_pending(
        connection,
        profile_id=claim.profile_id,
        source_path=claim.source_path,
        copy_index=claim.copy_index,
        result_json=result_json,
        output_sha256=output_sha256,
        now=now,
    )
    return True


def complete_claim(
    connection: Connection,
    claim: UniqClaim,
    *,
    output_sha256: str,
    result_json: str,
    published_path: Path,
    published_result_path: Path,
    now: datetime,
    lease_seconds: int,
) -> bool:
    """Publish one valid copy into the source cursor exactly once.

    The claim, the ``use_count`` increment and the cursor move commit together.
    A source whose hash or usage count changed since the claim is left
    untouched and ``False`` is returned.

    Args:
        connection: Open connection to the operational database.
        claim: Claim that owns the produced output.
        output_sha256: SHA-256 of the published MP4.
        result_json: Canonical validated result document.
        published_path: Final MP4 path.
        published_result_path: Final result sidecar path.
        now: Current aware UTC time.
        lease_seconds: Grace period that keeps other producers from adopting
            the completed claim while this one journals it.

    Returns:
        ``True`` when the claim and the source row were updated.
    """
    stamp = _stamp(now)
    grace = min(lease_seconds, _COMPLETION_GRACE_SECONDS)
    lease_until = _stamp(now + timedelta(seconds=grace))
    connection.begin()
    try:
        completed = _complete_locked(
            connection,
            claim,
            output_sha256=output_sha256,
            result_json=result_json,
            published_path=published_path,
            published_result_path=published_result_path,
            lease_until=lease_until,
            stamp=stamp,
            now=now,
        )
        if not completed:
            connection.rollback()
            return False
        connection.commit()
        return True
    except BaseException:
        connection.rollback()
        raise


def _already_counted(connection: Connection, claim: UniqClaim) -> bool:
    """Return whether this logical copy already advanced the source counter.

    A QC retry re-renders the same claim without a new source version, so the
    first completion already incremented ``use_count``. Accepting that exact
    counter keeps the retry from failing and never counts the copy twice.
    """
    source = get_source(connection, claim.source_path)
    return (
        source is not None
        and source.sha256 == claim.source_sha256
        and source.use_count >= claim.copy_index
    )


def mark_journaled(connection: Connection, claim: UniqClaim, now: datetime) -> None:
    """Remember that the valid output of *claim* reached the run journal."""
    connection.execute(
        _JOURNALED,
        (_stamp(now), claim.profile_id, claim.source_path, claim.copy_index, COMPLETED),
    )
    connection.commit()


def release_claim(
    connection: Connection,
    claim: UniqClaim,
    *,
    error: str,
    now: datetime,
) -> None:
    """Return a claimed copy to the retry pool after a transient failure."""
    connection.execute(
        _RELEASE,
        (
            RETRY,
            error,
            _stamp(now),
            _stamp(now),
            claim.profile_id,
            claim.source_path,
            claim.copy_index,
            RUNNING,
            claim.owner,
        ),
    )
    connection.commit()


def fail_claim(connection: Connection, claim: UniqClaim, *, error: str, now: datetime) -> None:
    """Close a claimed copy permanently so it cannot block the queue."""
    _close_claim(connection, claim, status=FAILED, error=error, now=now)


def invalidate_claim(
    connection: Connection,
    claim: UniqClaim,
    *,
    error: str,
    now: datetime,
) -> None:
    """Keep a copy of a vanished or replaced source reusable for its new version."""
    _close_claim(connection, claim, status=SOURCE_FAILED, error=error, now=now)


def _close_claim(
    connection: Connection,
    claim: UniqClaim,
    *,
    status: str,
    error: str,
    now: datetime,
) -> None:
    """Move one owned claim out of the running state with *status*.

    A completed claim may already own a ``qc_pending`` journal item, including
    one created by a producer tick that adopted it after a crash. Leaving that
    item open would hold an in-flight slot forever once the claim stops being
    ``completed`` and the QC queue can no longer select it, so the item is
    closed in the same transaction.
    """
    stamp = _stamp(now)
    changed = connection.execute(
        _FAIL,
        (
            status,
            error,
            stamp,
            stamp,
            claim.profile_id,
            claim.source_path,
            claim.copy_index,
            RUNNING,
            RETRY,
            COMPLETED,
            claim.owner,
        ),
    ).rowcount
    if changed:
        generator_runs.fail_qc_item(
            connection,
            run_id=claim.run_id,
            profile=claim.profile_id,
            file=claim.item,
            error=error,
            now=stamp,
        )
    connection.commit()


def get_uniq_cursor(connection: Connection, language: str, profile_id: str) -> str | None:
    """Return the last committed source path of the uniq namespace."""
    row = connection.execute(
        "SELECT last_path FROM uniq_cursors WHERE language = ? AND profile_id = ?",
        (language, profile_id),
    ).fetchone()
    if row is None or row["last_path"] is None:
        return None
    return str(row["last_path"])


def _adoptable(
    connection: Connection,
    language: str,
    profile_id: str,
    exclude: frozenset[str],
    now: datetime,
) -> UniqClaim | None:
    """Return the oldest finished-but-not-journaled claim outside *exclude*."""
    rows = connection.execute(
        _UNFINISHED.format(columns=_CLAIM_COLUMNS),
        (language, profile_id, COMPLETED, _stamp(now), _SCAN_LIMIT),
    ).fetchall()
    for row in rows:
        claim = claim_from_row(row)
        if claim.source_path not in exclude:
            return claim
    return None


def _resumable(
    connection: Connection,
    language: str,
    profile_id: str,
    exclude: frozenset[str],
    now: datetime,
) -> UniqClaim | None:
    """Return an expired running claim or a retry claim outside *exclude*."""
    stamp = _stamp(now)
    offset = 0
    while True:
        rows = connection.execute(
            _RESUMABLE.format(columns=_CLAIM_COLUMNS),
            (language, profile_id, RUNNING, RETRY, RETRY, stamp, _SCAN_LIMIT, offset),
        ).fetchall()
        if not rows:
            return None
        closed = 0
        for row in rows:
            claim = claim_from_row(row)
            if claim.source_path in exclude:
                continue
            if not _source_version_available(connection, claim):
                continue
            if _source_exhausted(
                connection,
                profile_id=profile_id,
                source_path=claim.source_path,
                source_sha256=claim.source_sha256,
            ):
                if _close_exhausted_claim(connection, claim, now=now, stamp=stamp):
                    closed += 1
                continue
            return claim
        if len(rows) < _SCAN_LIMIT:
            return None
        # Closed rows dropped out of the queue, so the next page starts earlier.
        offset += len(rows) - closed


def _close_exhausted_claim(
    connection: Connection,
    claim: UniqClaim,
    *,
    now: datetime,
    stamp: str,
) -> bool:
    """Close an active or adoptable claim of an already exhausted source."""
    reason = _EXHAUSTED_ERROR
    connection.begin()
    try:
        changed = connection.execute(
            _CLOSE_EXHAUSTED,
            (
                FAILED,
                reason,
                stamp,
                stamp,
                claim.profile_id,
                claim.source_path,
                claim.copy_index,
                claim.source_sha256,
                RETRY,
                RUNNING,
                COMPLETED,
                stamp,
            ),
        ).rowcount
        if changed == 0:
            connection.rollback()
            return False
        uniq_qc.fail_exhausted(
            connection,
            profile_id=claim.profile_id,
            source_path=claim.source_path,
            copy_index=claim.copy_index,
            reason=reason,
            now=now,
        )
        generator_runs.fail_qc_item(
            connection,
            run_id=claim.run_id,
            profile=claim.profile_id,
            file=claim.item,
            error=reason,
            now=stamp,
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    logger.bind(
        profile_id=claim.profile_id,
        source=claim.source_path,
        copy_index=claim.copy_index,
    ).warning("Uniq закрыл claim исчерпанного источника: {}", reason)
    return True


def _new_source(
    connection: Connection,
    *,
    language: str,
    profile_id: str,
    owner: str,
    stamp: str,
    lease_until: str,
    item: str,
    run_id: str,
    attempt_root: Path,
    exclude_sources: frozenset[str],
) -> UniqClaim | None:
    """Insert a claim for the first free source after the uniq cursor."""
    if _item_owned(connection, profile_id, run_id, item):
        return None
    cursor = get_uniq_cursor(connection, language, profile_id)
    for source in _candidates(connection, language, profile_id, cursor):
        if source.path in exclude_sources:
            continue
        if _source_exhausted(
            connection,
            profile_id=profile_id,
            source_path=source.path,
            source_sha256=source.sha256,
        ):
            continue
        copy_index = source.use_count + 1
        existing = read_claim(connection, profile_id, source.path, copy_index)
        if existing is not None:
            reused = _reuse_claim(
                connection,
                existing,
                source,
                language=language,
                owner=owner,
                stamp=stamp,
                lease_until=lease_until,
                item=item,
                run_id=run_id,
                attempt_root=attempt_root,
            )
            if reused is not None:
                return reused
            continue
        inserted = _insert_claim(
            connection,
            source,
            copy_index=copy_index,
            language=language,
            profile_id=profile_id,
            owner=owner,
            stamp=stamp,
            lease_until=lease_until,
            item=item,
            run_id=run_id,
            attempt_root=attempt_root,
        )
        if inserted is not None:
            return inserted
        if _item_owned(connection, profile_id, run_id, item):
            return None
    return None


def _insert_claim(
    connection: Connection,
    source: SourceItem,
    *,
    copy_index: int,
    language: str,
    profile_id: str,
    owner: str,
    stamp: str,
    lease_until: str,
    item: str,
    run_id: str,
    attempt_root: Path,
) -> UniqClaim | None:
    """Insert the first claim of one source copy, or return ``None`` on a race."""
    attempt_dir = _attempt_dir(attempt_root, 1)
    try:
        connection.execute(
            _INSERT,
            (
                language,
                profile_id,
                source.path,
                copy_index,
                source.sha256,
                1,
                RUNNING,
                item,
                run_id,
                str(attempt_dir),
                owner,
                lease_until,
                stamp,
                stamp,
            ),
        )
        connection.commit()
    except IntegrityError:
        connection.rollback()
        return None
    return read_claim(connection, profile_id, source.path, copy_index)


def _candidates(
    connection: Connection,
    language: str,
    profile_id: str,
    cursor: str | None,
) -> Iterator[SourceItem]:
    """Yield non-exhausted sources after *cursor*, wrapping once to the beginning."""
    yield from _scan_candidates(connection, language, profile_id, cursor)
    if cursor is None:
        return
    for source in _scan_candidates(connection, language, profile_id, None):
        if source.path > cursor:
            return
        yield source


def _scan_candidates(
    connection: Connection,
    language: str,
    profile_id: str,
    after: str | None,
) -> Iterator[SourceItem]:
    """Page through sources after *after* and yield the non-exhausted ones."""
    position = after
    while True:
        page = list_next_sources(connection, language, profile_id, position, _SCAN_LIMIT)
        if not page:
            return
        for source in page:
            if not _source_exhausted(
                connection,
                profile_id=profile_id,
                source_path=source.path,
                source_sha256=source.sha256,
            ):
                yield source
        if len(page) < _SCAN_LIMIT:
            return
        position = page[-1].path


def _source_exhausted(
    connection: Connection,
    *,
    profile_id: str,
    source_path: str,
    source_sha256: str,
) -> bool:
    """Return whether a source version reached its limit or failed terminally.

    A source is exhausted after three QC-passed copies of the same profile and
    source version. A terminal copy failure also stops the source in the uniq
    layer: re-rendering the same defective copy would only repeat the incident.
    Retry, failed-check and not_checked rows without a canary pass never count
    as accepted copies.
    """
    if (
        uniq_qc.count_passed(
            connection,
            profile_id=profile_id,
            source_path=source_path,
            source_sha256=source_sha256,
        )
        >= 3
    ):
        return True
    row = connection.execute(
        """
        SELECT 1 FROM uniq_claims
        WHERE profile_id = ? AND source_path = ? AND source_sha256 = ? AND status = ?
        LIMIT 1
        """,
        (profile_id, source_path, source_sha256, FAILED),
    ).fetchone()
    return row is not None


def _reset_reused_claim(
    connection: Connection,
    claim: UniqClaim,
    *,
    language: str,
    source_sha256: str,
    attempt: int,
    item: str,
    run_id: str,
    attempt_dir: Path,
    owner: str,
    lease_until: str,
    stamp: str,
) -> bool:
    """Rewrite the claim, close its old item and drop its old QC state.

    A completed claim may be reused after its source is imported with new
    bytes while the old journal item still waits in ``qc_pending``. That item
    would hold an in-flight slot forever once the QC row is deleted, so it is
    closed in the same transaction before the QC row is dropped.
    """
    try:
        connection.begin()
        changed = connection.execute(
            _REUSE,
            _reuse_args(
                claim,
                language=language,
                source_sha256=source_sha256,
                attempt=attempt,
                item=item,
                run_id=run_id,
                attempt_dir=attempt_dir,
                owner=owner,
                lease_until=lease_until,
                stamp=stamp,
            ),
        ).rowcount
        if changed == 0:
            connection.rollback()
            return False
        generator_runs.fail_qc_item(
            connection,
            run_id=claim.run_id,
            profile=claim.profile_id,
            file=claim.item,
            error="источник uniq импортирован заново: item старой версии снят",
            now=stamp,
        )
        uniq_qc.reset_for_claim(
            connection,
            profile_id=claim.profile_id,
            source_path=claim.source_path,
            copy_index=claim.copy_index,
            clear_attempts=claim.source_sha256 != source_sha256,
        )
        connection.commit()
    except IntegrityError:
        connection.rollback()
        return False
    except BaseException:
        connection.rollback()
        raise
    return True


def _reuse_claim(
    connection: Connection,
    claim: UniqClaim,
    source: SourceItem,
    *,
    language: str,
    owner: str,
    stamp: str,
    lease_until: str,
    item: str,
    run_id: str,
    attempt_root: Path,
) -> UniqClaim | None:
    """Move a claim of an older source version to the current one.

    A source re-imported with a new hash resets ``use_count`` but keeps the old
    claims of its path. Reusing the claim of the same copy index starts a fresh
    attempt instead of letting the old version block the source forever. A
    running claim with a live lease belongs to another producer and is left
    alone; a terminal claim, or an expired running one, is taken over.

    Returns:
        The reused claim, or ``None`` when the claim still owns the copy.
    """
    if claim.source_sha256 == source.sha256 and claim.status != SOURCE_FAILED:
        return None
    if claim.status == RUNNING and claim.lease_until >= stamp:
        return None
    version_changed = claim.source_sha256 != source.sha256
    attempt = 1 if version_changed else min(claim.attempt + 1, 3)
    attempt_dir = _attempt_dir(attempt_root, attempt)
    if not _reset_reused_claim(
        connection,
        claim,
        language=language,
        source_sha256=source.sha256,
        attempt=attempt,
        item=item,
        run_id=run_id,
        attempt_dir=attempt_dir,
        owner=owner,
        lease_until=lease_until,
        stamp=stamp,
    ):
        return None
    return _reused_claim(
        claim,
        language=language,
        source_sha256=source.sha256,
        attempt=attempt,
        item=item,
        run_id=run_id,
        attempt_dir=attempt_dir,
        owner=owner,
        lease_until=lease_until,
        stamp=stamp,
    )


def _source_version_available(connection: Connection, claim: UniqClaim) -> bool:
    """Return whether the claimed source version may be rendered again."""
    try:
        source = get_source(connection, claim.source_path)
    except ValueError:
        return False
    return source is not None and source.missing_at is None and source.sha256 == claim.source_sha256


def _item_owned(
    connection: Connection,
    profile_id: str,
    run_id: str,
    item: str,
    exclude: tuple[str, int] | None = None,
) -> bool:
    """Return whether another claim already owns this run item."""
    rows = connection.execute(_ITEM_OWNED, (profile_id, run_id, item)).fetchall()
    for row in rows:
        key = (str(row["source_path"]), int(row["copy_index"]))
        if exclude is None or key != exclude:
            return True
    return False


def _already_journaled(connection: Connection, claim: UniqClaim, now: datetime) -> bool:
    """Return whether a completed claim already reached the journal.

    A crash between ``journal.downloaded`` and the claim flag leaves the flag
    at zero. The generator row is the source of truth there, so the claim is
    marked and the producer moves on instead of journaling a duplicate item.
    """
    if claim.journaled:
        return True
    row = connection.execute(
        """
        SELECT status FROM generator_items
        WHERE run_id = ? AND profile = ? AND file = ?
        """,
        (claim.run_id, claim.profile_id, claim.item),
    ).fetchone()
    if row is None or str(row["status"]) not in _HANDLED_ITEM_STATUSES:
        return False
    mark_journaled(connection, claim, now)
    return True


def _set_uniq_cursor(
    connection: Connection,
    language: str,
    profile_id: str,
    path: str,
    now: str,
) -> None:
    """Store the last processed path of the uniq namespace."""
    connection.execute(_INSERT_CURSOR, (language, profile_id, path, now))


def _attempt_dir(root: Path, attempt: int) -> Path:
    """Return the attempt directory below *root*."""
    return root / f"attempt-{attempt}"


def _stamp(value: datetime) -> str:
    """Return an aware datetime as an ISO 8601 UTC string."""
    return value.astimezone(UTC).isoformat()


__all__ = [
    "COMPLETED",
    "FAILED",
    "RETRY",
    "RUNNING",
    "SOURCE_FAILED",
    "UniqClaim",
    "claim_next",
    "complete_claim",
    "count_active_claims",
    "count_resumable_claims",
    "fail_claim",
    "get_uniq_cursor",
    "invalidate_claim",
    "list_claims",
    "mark_journaled",
    "read_claim",
    "read_claim_by_item",
    "release_claim",
]
