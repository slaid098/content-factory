"""Row leases of the supplier video queue.

A lease keeps a queued row away from other ticks without touching its status:
the claim writes ``lease_owner`` and ``lease_until``, and only the step that
brings the row to a result changes ``status``. A claim is one ``UPDATE ...
RETURNING`` statement, so two processes cannot take the same row; on
PostgreSQL the inner select skips rows locked by a concurrent claim.

Times are aware UTC and stored as ISO 8601, the same shape as
:mod:`content_factory.db.supplier_gate`.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from datetime import datetime, timedelta

from content_factory.db.connection import Connection
from content_factory.schemas.supplier.runtime import ClaimedVideo

_CLAIM = """
UPDATE videos
SET lease_owner = ?, lease_until = ?
WHERE video_id IN (
    SELECT video_id FROM videos
    WHERE status = ?
      {languages}
      AND (lease_until IS NULL OR lease_until <= ?)
    ORDER BY discovered_at, video_id
    LIMIT ?
    {lock}
)
RETURNING video_id
"""

_RELEASE = """
UPDATE videos
SET lease_owner = NULL, lease_until = NULL
WHERE lease_owner = ? AND video_id IN ({placeholders})
"""


def claim_batch(
    conn: Connection,
    *,
    status: str,
    limit: int,
    owner: str,
    now: datetime,
    ttl: float,
    languages: Collection[str] | None = None,
) -> tuple[ClaimedVideo, ...]:
    """Lease up to ``limit`` queued rows of one status for ``owner``.

    The statement selects rows without a lease and rows whose lease is over
    (``lease_until <= now``), so a crashed tick never blocks the queue. A
    non-positive ``limit`` claims nothing, a non-positive ``ttl`` leaves the
    lease already expired and the next claim takes the row again.
    ``languages`` limits the claim to the languages that still have a
    production deficit; an empty collection claims nothing.

    Args:
        conn: Open connection to the operational database.
        status: Video status to claim, usually ``found`` or ``approved``.
        limit: Maximum number of rows to claim.
        owner: Identifier of the claiming tick.
        now: Current aware UTC time.
        ttl: Lease length in seconds.
        languages: Languages that may supply the batch; ``None`` keeps every
            language.

    Returns:
        Claimed rows; an empty tuple when the queue has no free row.
    """
    if limit <= 0:
        return ()
    allowed = None if languages is None else tuple(languages)
    if allowed is not None and not allowed:
        return ()
    lease_until = now + timedelta(seconds=ttl)
    lock = "FOR UPDATE SKIP LOCKED" if conn.dialect == "postgres" else ""
    language_filter = ""
    language_params: tuple[object, ...] = ()
    if allowed is not None:
        placeholders = ", ".join("?" for _ in allowed)
        language_filter = f"AND language IN ({placeholders})"
        language_params = allowed
    rows = conn.execute(
        _CLAIM.format(languages=language_filter, lock=lock),
        (owner, lease_until.isoformat(), status, *language_params, now.isoformat(), limit),
    ).fetchall()
    conn.commit()
    return tuple(
        ClaimedVideo(
            video_id=str(row["video_id"]),
            lease_owner=owner,
            lease_until=lease_until,
        )
        for row in rows
    )


def release_batch(conn: Connection, video_ids: Iterable[str], *, owner: str) -> int:
    """Drop the lease of ``owner`` on the given rows.

    Rows leased by another owner keep their lease, so a tick cannot release
    work of a parallel one.

    Args:
        conn: Open connection to the operational database.
        video_ids: Rows to release.
        owner: Owner whose lease is cleared.

    Returns:
        Number of released rows.
    """
    ids = tuple(video_ids)
    if not ids:
        return 0
    placeholders = ", ".join("?" for _ in ids)
    cursor = conn.execute(_RELEASE.format(placeholders=placeholders), (owner, *ids))
    conn.commit()
    return cursor.rowcount


__all__ = ["claim_batch", "release_batch"]
