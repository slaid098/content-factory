"""Claim rows of the uniq queue and the reads that decide the target.

A claim is one logical copy of one profile source. The row carries the lease,
the attempt directory and the published paths; the producer reads it as
:class:`UniqClaim` and the database module changes it through SQL statements.
The module also owns the row reads and the two counters the scheduler uses:
active claims hold a slot of the profile target, resumable claims may be taken
over by the next pass.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from content_factory.db import generator_runs

if TYPE_CHECKING:
    from pathlib import Path

    from content_factory.schemas.database.port import Connection, Row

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

_ITEM_CLAIM = """
SELECT {columns} FROM uniq_claims
WHERE profile_id = ? AND run_id = ? AND item = ?
"""

_READ = """
SELECT {columns} FROM uniq_claims
WHERE profile_id = ? AND source_path = ? AND copy_index = ?
"""

_ACTIVE_CLAIMS = """
SELECT COUNT(*) FROM uniq_claims c
WHERE c.profile_id = ?
  AND (
    c.status = ?
    OR (c.status = ? AND c.lease_until >= ?)
    OR (
      c.status = ? AND c.journaled = 0 AND NOT EXISTS (
        SELECT 1 FROM generator_items i
        WHERE i.run_id = c.run_id AND i.profile = c.profile_id AND i.file = c.item
          AND i.status IN ({statuses})
      )
    )
  )
""".format(statuses=", ".join("?" for _ in generator_runs.IN_FLIGHT_ITEM_STATUSES))

_RESUMABLE_CLAIMS = """
SELECT COUNT(*) FROM uniq_claims c
WHERE c.profile_id = ?
  AND (
    c.status = ?
    OR (c.status = ? AND c.lease_until < ?)
    OR (
      c.status = ? AND c.journaled = 0 AND c.lease_until < ? AND NOT EXISTS (
        SELECT 1 FROM generator_items i
        WHERE i.run_id = c.run_id AND i.profile = c.profile_id AND i.file = c.item
          AND i.status IN ({statuses})
      )
    )
  )
""".format(statuses=", ".join("?" for _ in generator_runs.IN_FLIGHT_ITEM_STATUSES))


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


def claim_from_row(row: Row) -> UniqClaim:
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
    return None if row is None else claim_from_row(row)


def read_claim_by_item(
    connection: Connection,
    profile_id: str,
    run_id: str,
    item: str,
) -> UniqClaim | None:
    """Return the claim that owns one journal item, or ``None``.

    The ``(profile_id, run_id, item)`` key is unique by schema, so later local
    steps such as assembly can find the validated result of the copy without
    carrying the whole claim through the journal.
    """
    row = connection.execute(
        _ITEM_CLAIM.format(columns=_CLAIM_COLUMNS),
        (profile_id, run_id, item),
    ).fetchone()
    return None if row is None else claim_from_row(row)


def list_claims(connection: Connection, profile_id: str) -> list[UniqClaim]:
    """Return every claim of *profile_id* in source and copy order."""
    rows = connection.execute(
        f"SELECT {_CLAIM_COLUMNS} FROM uniq_claims "
        "WHERE profile_id = ? ORDER BY source_path, copy_index",
        (profile_id,),
    ).fetchall()
    return [claim_from_row(row) for row in rows]


def count_active_claims(connection: Connection, profile_id: str, now: datetime) -> int:
    """Return the claims that still hold a slot of the profile target.

    A retry claim waits for the next attempt, a running claim owns a live
    lease, and a completed claim waits for its journal entry. An expired
    running claim is resumable but does not block the target: the next tick
    takes it over instead of planning another copy. A completed claim whose
    item already waits in the text or assembly queue is counted once through
    that item, so the crash window between ``journal.downloaded`` and
    ``mark_journaled`` does not double the deficit.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``uniq/shorts_ru``.
        now: Current aware UTC time used for the lease comparison.

    Returns:
        Number of active claims of the profile.
    """
    row = connection.execute(
        _ACTIVE_CLAIMS,
        (
            profile_id,
            RETRY,
            RUNNING,
            _stamp(now),
            COMPLETED,
            *generator_runs.IN_FLIGHT_ITEM_STATUSES,
        ),
    ).fetchone()
    return 0 if row is None else int(row[0])


def count_resumable_claims(connection: Connection, profile_id: str, now: datetime) -> int:
    """Return claims that the next run can retry or adopt.

    A retry claim is always resumable. An expired running claim and a
    completed claim whose journal entry is missing are resumable once their
    lease expires. A completed claim whose item already waits in the text or
    assembly queue is not resumable: that queue owns the copy now.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``uniq/shorts_ru``.
        now: Current aware UTC time used for the lease comparison.

    Returns:
        Number of claims the next run can take over.
    """
    row = connection.execute(
        _RESUMABLE_CLAIMS,
        (
            profile_id,
            RETRY,
            RUNNING,
            _stamp(now),
            COMPLETED,
            _stamp(now),
            *generator_runs.IN_FLIGHT_ITEM_STATUSES,
        ),
    ).fetchone()
    return 0 if row is None else int(row[0])


def _reuse_args(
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
) -> tuple[object, ...]:
    """Return the SQL arguments of reusing one claim for a new source version."""
    return (
        language,
        source_sha256,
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
    )


def _reused_claim(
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
) -> UniqClaim:
    """Return the in-memory state of a claim reused for a new source version."""
    return replace(
        claim,
        language=language,
        source_sha256=source_sha256,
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
    "claim_from_row",
    "count_active_claims",
    "count_resumable_claims",
    "list_claims",
    "read_claim",
    "read_claim_by_item",
]
