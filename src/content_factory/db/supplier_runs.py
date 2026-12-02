"""Journal of supplier flow runs.

Every tick of a flow writes one row before it takes work and closes it after:
the counters say how many rows the tick took, produced and skipped, and the
status says whether it worked, failed or found nothing. ``empty`` marks a tick
without work and is not an error, so the next tick starts from the queue
instead of from a failure counter.
"""

from __future__ import annotations

from datetime import datetime

from content_factory.db.connection import Connection
from content_factory.db.errors import DatabaseError

RUNNING = "running"
DONE = "done"
FAILED = "failed"
EMPTY = "empty"

_SUCCEEDED = (DONE, EMPTY)

_START = """
INSERT INTO flow_runs (flow, started_at, finished_at, status)
VALUES (?, ?, NULL, ?)
RETURNING id
"""

_FINISH = """
UPDATE flow_runs
SET finished_at = ?, taken = ?, produced = ?, skipped = ?, status = ?, error = ?
WHERE id = ? AND finished_at IS NULL
"""

_LAST_STARTED = "SELECT MAX(started_at) FROM flow_runs WHERE flow = ?"

_LAST_SUCCEEDED = """
SELECT MAX(finished_at) FROM flow_runs
WHERE flow = ? AND status IN (?, ?)
"""


def start_run(conn: Connection, flow: str, *, now: datetime) -> int:
    """Open a running row for one tick of ``flow``.

    Every call inserts a new row, so the previous runs stay readable in the
    journal.

    Args:
        conn: Open connection to the operational database.
        flow: Name of the flow such as ``stock_topup``.
        now: Current aware UTC time.

    Returns:
        Identifier of the new run row.

    Raises:
        DatabaseError: The insert returned no identifier.
    """
    row = conn.execute(_START, (flow, now.isoformat(), RUNNING)).fetchone()
    conn.commit()
    if row is None:
        raise DatabaseError("flow run id was not returned")
    return int(row["id"])


def finish_run(
    conn: Connection,
    run_id: int,
    *,
    now: datetime,
    status: str,
    taken: int = 0,
    produced: int = 0,
    skipped: int = 0,
    error: str | None = None,
) -> None:
    """Close a running row with its counters and final status.

    Only a run without ``finished_at`` is closed: a second call keeps the
    first moment and the first counters, so a late cleanup cannot rewrite the
    history of a finished tick.

    Args:
        conn: Open connection to the operational database.
        run_id: Row returned by :func:`start_run`.
        now: Current aware UTC time.
        status: Final status: ``done``, ``failed`` or ``empty``.
        taken: Rows the tick claimed.
        produced: Rows that reached their result.
        skipped: Rows the tick left for the next one.
        error: Failure reason of a ``failed`` tick.
    """
    conn.execute(
        _FINISH,
        (now.isoformat(), taken, produced, skipped, status, error, run_id),
    )
    conn.commit()


def last_started_at(conn: Connection, flow: str) -> datetime | None:
    """Return the start of the latest tick of ``flow``.

    Args:
        conn: Open connection to the operational database.
        flow: Name of the flow.

    Returns:
        Start moment of the latest run, or ``None`` without runs.
    """
    if not conn.has_table("flow_runs"):
        return None
    return _parse_time(_scalar(conn, _LAST_STARTED, (flow,)))


def last_success_at(conn: Connection, flow: str) -> datetime | None:
    """Return the end of the latest successful tick of ``flow``.

    A tick that found no work is a success as well: ``empty`` is not an error.

    Args:
        conn: Open connection to the operational database.
        flow: Name of the flow.

    Returns:
        End moment of the latest ``done`` or ``empty`` run, or ``None``.
    """
    if not conn.has_table("flow_runs"):
        return None
    return _parse_time(_scalar(conn, _LAST_SUCCEEDED, (flow, *_SUCCEEDED)))


def _scalar(conn: Connection, sql: str, params: tuple[str, ...]) -> str | None:
    """Return the single value of a one-row aggregate query."""
    row = conn.execute(sql, params).fetchone()
    if row is None or row[0] is None:
        return None
    return str(row[0])


def _parse_time(value: str | None) -> datetime | None:
    """Parse an ISO 8601 timestamp stored in the database."""
    return datetime.fromisoformat(value) if value is not None else None


__all__ = [
    "DONE",
    "EMPTY",
    "FAILED",
    "RUNNING",
    "finish_run",
    "last_started_at",
    "last_success_at",
    "start_run",
]
