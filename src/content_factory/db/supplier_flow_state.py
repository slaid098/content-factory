"""Pause and progress state of supplier flow steps.

The state is keyed by the flow name, so a pause of one step never stops
another one. ``pause_flow`` and ``resume_flow`` upsert the row and are safe to
repeat; the success marker resets the empty streak, so a flow that moved work
does not look idle.
"""

from __future__ import annotations

from datetime import datetime

from content_factory.db.connection import Connection
from content_factory.schemas.supplier.runtime import FlowState

_READ = """
SELECT flow, paused_until, pause_reason, last_success_at, empty_streak, updated_at
FROM flow_state
WHERE flow = ?
"""

_PAUSE = """
INSERT INTO flow_state (flow, paused_until, pause_reason, empty_streak, updated_at)
VALUES (?, ?, ?, 0, ?)
ON CONFLICT (flow) DO UPDATE SET
    paused_until = excluded.paused_until,
    pause_reason = excluded.pause_reason,
    updated_at = excluded.updated_at
"""

_RESUME = """
INSERT INTO flow_state (flow, paused_until, pause_reason, empty_streak, updated_at)
VALUES (?, NULL, NULL, 0, ?)
ON CONFLICT (flow) DO UPDATE SET
    paused_until = NULL,
    pause_reason = NULL,
    updated_at = excluded.updated_at
"""

_SUCCESS = """
INSERT INTO flow_state (flow, last_success_at, empty_streak, updated_at)
VALUES (?, ?, 0, ?)
ON CONFLICT (flow) DO UPDATE SET
    last_success_at = excluded.last_success_at,
    empty_streak = 0,
    updated_at = excluded.updated_at
"""


def read_flow_state(conn: Connection, flow: str) -> FlowState | None:
    """Return the stored state of one flow.

    Args:
        conn: Open connection to the operational database.
        flow: Name of the flow.

    Returns:
        The stored state, or ``None`` when the flow never wrote one.
    """
    if not conn.has_table("flow_state"):
        return None
    row = conn.execute(_READ, (flow,)).fetchone()
    if row is None:
        return None
    return FlowState(
        flow=str(row["flow"]),
        paused_until=_parse_time(row["paused_until"]),
        pause_reason=_optional_str(row["pause_reason"]),
        last_success_at=_parse_time(row["last_success_at"]),
        empty_streak=int(row["empty_streak"] or 0),
        updated_at=_required_time(row["updated_at"]),
    )


def pause_flow(
    conn: Connection,
    flow: str,
    *,
    until: datetime,
    reason: str,
    now: datetime,
) -> None:
    """Pause ``flow`` until ``until`` with a stored reason.

    Repeating the pause only refreshes its end and reason; the last success
    and the empty streak stay as they were.

    Args:
        conn: Open connection to the operational database.
        flow: Name of the flow.
        until: Earliest moment the automatic tick may run again.
        reason: Human-readable pause reason.
        now: Current aware UTC time.
    """
    conn.execute(_PAUSE, (flow, until.isoformat(), reason, now.isoformat()))
    conn.commit()


def resume_flow(conn: Connection, flow: str, *, now: datetime) -> None:
    """Clear the pause of ``flow`` so automatic ticks may run again.

    A missing state row is created unpaused, so a resume is safe before the
    first tick.

    Args:
        conn: Open connection to the operational database.
        flow: Name of the flow.
        now: Current aware UTC time.
    """
    conn.execute(_RESUME, (flow, now.isoformat()))
    conn.commit()


def mark_success(conn: Connection, flow: str, *, now: datetime) -> None:
    """Store the success moment of ``flow`` and reset its empty streak.

    The pause fields are untouched: a successful manual run does not lift the
    pause of the automatic ticks.

    Args:
        conn: Open connection to the operational database.
        flow: Name of the flow.
        now: Current aware UTC time.
    """
    conn.execute(_SUCCESS, (flow, now.isoformat(), now.isoformat()))
    conn.commit()


def _optional_str(value: object) -> str | None:
    """Return a nullable text column as a string."""
    return None if value is None else str(value)


def _parse_time(value: object) -> datetime | None:
    """Parse an ISO 8601 timestamp stored in the database."""
    return datetime.fromisoformat(str(value)) if value is not None else None


def _required_time(value: object) -> datetime:
    """Parse a timestamp the schema guarantees to be present.

    Raises:
        ValueError: The stored value is ``NULL`` or not an ISO 8601 time.
    """
    if value is None:
        raise ValueError("flow_state.updated_at is NULL despite migration 0016")
    return datetime.fromisoformat(str(value))


__all__ = ["mark_success", "pause_flow", "read_flow_state", "resume_flow"]
