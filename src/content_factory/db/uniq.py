"""Claims and cursors of the independent uniq producer.

One claim is one logical copy of one profile source. The primary key
``(profile_id, source_path, copy_index)`` is the race guard: two producers that
read the same cursor cannot both insert the same claim, and the loser moves on
to the next source. A lease lets a crashed producer be taken over after its
lease expires, while an unfinished completed claim stays adoptable until its
output is journaled.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from content_factory.db import generator_runs
from content_factory.db.errors import IntegrityError
from content_factory.db.sources import get_source, list_next_sources, mark_used_if

if TYPE_CHECKING:
    from collections.abc import Sequence

    from content_factory.db.connection import Connection
    from content_factory.schemas.database.port import Row
    from content_factory.schemas.generator.uniqueizer import SourceItem

RUNNING = "running"
RETRY = "retry"
COMPLETED = "completed"
FAILED = "failed"
SOURCE_FAILED = "source_failed"

_CLAIM_COLUMNS = (
    "language, profile_id, source_path, copy_index, source_sha256, attempt, status, "
    "item, run_id, attempt_dir, previous_attempt_dir, published_path, "
    "published_result_path, output_sha256, result_json, error, owner, lease_until, "
    "journaled, created_at, updated_at"
)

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
LIMIT ?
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

_READ = """
SELECT {columns} FROM uniq_claims
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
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
_HANDLED_ITEM_STATUSES = (
    *generator_runs.GENERATION_DONE_STATUSES,
    generator_runs.ITEM_FAILED,
)


@dataclass(frozen=True, slots=True)
class UniqClaim:
    """One claim row with the state the producer needs."""

    language: str
    profile_id: str
    source_path: str
    copy_index: int
    source_sha256: str
    attempt: int
    status: str
    item: str
    run_id: str
    attempt_dir: str | None
    previous_attempt_dir: str | None
    published_path: str | None
    published_result_path: str | None
    output_sha256: str | None
    result_json: str | None
    error: str | None
    owner: str
    lease_until: str
    journaled: bool
    created_at: str
    updated_at: str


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
    claim = _adoptable(connection, language, profile_id, exclude_sources, now)
    if claim is not None:
        if _already_journaled(connection, claim, now):
            return claim_next(
                connection,
                language=language,
                profile_id=profile_id,
                owner=owner,
                now=now,
                lease_seconds=lease_seconds,
                item=item,
                run_id=run_id,
                attempt_root=attempt_root,
                exclude_sources=exclude_sources | {claim.source_path},
            )
        if _item_owned(
            connection,
            profile_id,
            run_id,
            item,
            exclude=(claim.source_path, claim.copy_index),
        ):
            return None
        try:
            changed = connection.execute(
                _ADOPT,
                (
                    item,
                    run_id,
                    owner,
                    lease_until,
                    stamp,
                    profile_id,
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
    claim = _resumable(connection, language, profile_id, exclude_sources, now)
    if claim is not None:
        if _item_owned(
            connection,
            profile_id,
            run_id,
            item,
            exclude=(claim.source_path, claim.copy_index),
        ):
            return None
        attempt = claim.attempt + 1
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
                    profile_id,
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
    source = _new_source(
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
    return source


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
            connection.rollback()
            return False
        used = mark_used_if(
            connection,
            claim.source_path,
            claim.source_sha256,
            claim.copy_index - 1,
            stamp,
        )
        if used == 0:
            connection.rollback()
            return False
        _set_uniq_cursor(
            connection,
            claim.language,
            claim.profile_id,
            claim.source_path,
            stamp,
        )
        connection.commit()
        return True
    except BaseException:
        connection.rollback()
        raise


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
    """Move one owned claim out of the running state with *status*."""
    connection.execute(
        _FAIL,
        (
            status,
            error,
            _stamp(now),
            _stamp(now),
            claim.profile_id,
            claim.source_path,
            claim.copy_index,
            RUNNING,
            RETRY,
            COMPLETED,
            claim.owner,
        ),
    )
    connection.commit()


def read_claim(
    connection: Connection,
    profile_id: str,
    source_path: str,
    copy_index: int,
) -> UniqClaim | None:
    """Return one claim by its logical key, or ``None``."""
    row = connection.execute(
        _READ.format(columns=_CLAIM_COLUMNS),
        (profile_id, source_path, copy_index),
    ).fetchone()
    return None if row is None else _claim(row)


def list_claims(connection: Connection, profile_id: str) -> list[UniqClaim]:
    """Return every claim of *profile_id* in source and copy order."""
    rows = connection.execute(
        f"SELECT {_CLAIM_COLUMNS} FROM uniq_claims "
        "WHERE profile_id = ? ORDER BY source_path, copy_index",
        (profile_id,),
    ).fetchall()
    return [_claim(row) for row in rows]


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
        claim = _claim(row)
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
    rows = connection.execute(
        _RESUMABLE.format(columns=_CLAIM_COLUMNS),
        (language, profile_id, RUNNING, RETRY, RETRY, _stamp(now), _SCAN_LIMIT),
    ).fetchall()
    for row in rows:
        claim = _claim(row)
        if claim.source_path in exclude:
            continue
        if not _source_version_available(connection, claim):
            continue
        return claim
    return None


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
            if _item_owned(connection, profile_id, run_id, item):
                return None
            continue
        return read_claim(connection, profile_id, source.path, copy_index)
    return None


def _candidates(
    connection: Connection,
    language: str,
    profile_id: str,
    cursor: str | None,
) -> Sequence[SourceItem]:
    """Return sources after *cursor*, wrapping once to the beginning."""
    sources = list_next_sources(connection, language, profile_id, cursor, _SCAN_LIMIT)
    if sources or cursor is None:
        return sources
    return list_next_sources(connection, language, profile_id, None, _SCAN_LIMIT)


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
    attempt = claim.attempt + 1
    attempt_dir = _attempt_dir(attempt_root, attempt)
    try:
        changed = connection.execute(
            _REUSE,
            (
                language,
                source.sha256,
                attempt,
                RUNNING,
                item,
                run_id,
                str(attempt_dir),
                owner,
                lease_until,
                stamp,
                claim.profile_id,
                claim.source_path,
                claim.copy_index,
                claim.status,
                claim.source_sha256,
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
        language=language,
        source_sha256=source.sha256,
        attempt=attempt,
        status=RUNNING,
        item=item,
        run_id=run_id,
        attempt_dir=str(attempt_dir),
        previous_attempt_dir=None,
        published_path=None,
        published_result_path=None,
        output_sha256=None,
        result_json=None,
        error=None,
        owner=owner,
        lease_until=lease_until,
        journaled=False,
        updated_at=stamp,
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


def _claim(row: Row) -> UniqClaim:
    """Build one claim from a database row."""
    return UniqClaim(
        language=str(row["language"]),
        profile_id=str(row["profile_id"]),
        source_path=str(row["source_path"]),
        copy_index=int(row["copy_index"]),
        source_sha256=str(row["source_sha256"]),
        attempt=int(row["attempt"]),
        status=str(row["status"]),
        item=str(row["item"]),
        run_id=str(row["run_id"]),
        attempt_dir=None if row["attempt_dir"] is None else str(row["attempt_dir"]),
        previous_attempt_dir=(
            None if row["previous_attempt_dir"] is None else str(row["previous_attempt_dir"])
        ),
        published_path=None if row["published_path"] is None else str(row["published_path"]),
        published_result_path=(
            None if row["published_result_path"] is None else str(row["published_result_path"])
        ),
        output_sha256=None if row["output_sha256"] is None else str(row["output_sha256"]),
        result_json=None if row["result_json"] is None else str(row["result_json"]),
        error=None if row["error"] is None else str(row["error"]),
        owner=str(row["owner"]),
        lease_until=str(row["lease_until"]),
        journaled=bool(row["journaled"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


__all__ = [
    "COMPLETED",
    "FAILED",
    "RETRY",
    "RUNNING",
    "SOURCE_FAILED",
    "UniqClaim",
    "claim_next",
    "complete_claim",
    "fail_claim",
    "get_uniq_cursor",
    "invalidate_claim",
    "list_claims",
    "mark_journaled",
    "read_claim",
    "release_claim",
]
