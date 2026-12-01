"""Atomic claim and finish of one supplier session.

The gate lives in the database instead of ``runtime_state``: a claim is one
compare-and-set statement, so two concurrent ticks of the same profile cannot
both start a session. ``next_session_at`` is written at claim time, before the
browser opens, so a crash after the claim still keeps the next run away until
the interval ends.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import cast

from content_factory.schemas.database.port import Connection
from content_factory.schemas.supplier.session import SupplierSession

_CLAIM_INSERT = """
INSERT INTO supplier_sessions (profile_id, next_session_at, claimed_at, updated_at)
VALUES (?, NULL, NULL, ?)
ON CONFLICT (profile_id) DO NOTHING
"""

_CLAIM_UPDATE = """
UPDATE supplier_sessions
SET claimed_at = ?, next_session_at = ?, updated_at = ?
WHERE profile_id = ?
  AND (next_session_at IS NULL OR next_session_at <= ?)
  AND (claimed_at IS NULL OR claimed_at <= ?)
RETURNING profile_id
"""

_FINISH = """
UPDATE supplier_sessions
SET claimed_at = NULL, next_session_at = ?, updated_at = ?
WHERE profile_id = ?
"""

_READ = """
SELECT profile_id, next_session_at, claimed_at, updated_at
FROM supplier_sessions
WHERE profile_id = ?
"""


def claim_session(
    conn: Connection,
    profile_id: str,
    *,
    now: datetime,
    interval: float,
    stale_after: float,
) -> bool:
    """Claim the next supplier session of one profile.

    The insert creates the gate row on the first run. The update is a single
    conditional statement: it succeeds only when the previous session is over,
    its interval has elapsed and no newer claim is still active. The new
    ``next_session_at`` is stored before the browser opens, so a later failure
    cannot shorten the pause.

    Args:
        conn: Open connection to the operational database.
        profile_id: Profile of the supplier engine.
        now: Current aware UTC time.
        interval: Minimum pause before the next session, in seconds.
        stale_after: Age after which an unfinished claim may be taken over.

    Returns:
        ``True`` when this caller owns the session, ``False`` when the gate is
        closed or another run already claimed it.
    """
    next_session_at = now + timedelta(seconds=interval)
    stale_before = now - timedelta(seconds=stale_after)
    serialized = now.isoformat()
    conn.execute(_CLAIM_INSERT, (profile_id, serialized))
    row = conn.execute(
        _CLAIM_UPDATE,
        (
            serialized,
            next_session_at.isoformat(),
            serialized,
            profile_id,
            serialized,
            stale_before.isoformat(),
        ),
    ).fetchone()
    conn.commit()
    return row is not None


def finish_session(
    conn: Connection,
    profile_id: str,
    *,
    now: datetime,
    next_session_at: datetime,
) -> None:
    """Close the active session and set the final pause of the profile.

    Args:
        conn: Open connection to the operational database.
        profile_id: Profile of the supplier engine.
        now: Current aware UTC time.
        next_session_at: Earliest moment of the next session.
    """
    conn.execute(
        _FINISH,
        (next_session_at.isoformat(), now.isoformat(), profile_id),
    )
    conn.commit()


def read_session(conn: Connection, profile_id: str) -> SupplierSession | None:
    """Return the gate row of one profile for logs and tests.

    Args:
        conn: Open connection to the operational database.
        profile_id: Profile of the supplier engine.

    Returns:
        The stored gate row, or ``None`` when the table or the row is absent.
    """
    if not conn.has_table("supplier_sessions"):
        return None
    row = conn.execute(_READ, (profile_id,)).fetchone()
    if row is None:
        return None
    return SupplierSession(
        profile_id=str(row["profile_id"]),
        next_session_at=_parse_time(row["next_session_at"]),
        claimed_at=_parse_time(row["claimed_at"]),
        updated_at=cast(datetime, _parse_time(row["updated_at"])),
    )


def _parse_time(value: str | None) -> datetime | None:
    """Parse an ISO 8601 timestamp stored in the database."""
    return datetime.fromisoformat(value) if value is not None else None


__all__ = ["claim_session", "finish_session", "read_session"]
