"""Run journal rows shared by the supplier tick flows.

Every tick opens one ``flow_runs`` row before it takes work and closes it
after, even when the step raises. An empty queue or a paused step closes the
row as ``empty``: it is not an error.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from content_factory.db.connection import connect
from content_factory.db.supplier_runs import EMPTY, finish_run, start_run
from content_factory.schemas.supplier.results import BatchReport


def start_row(db_path: Path, flow: str, now: datetime) -> int:
    """Open one running row of a flow.

    Args:
        db_path: Path to the operational database.
        flow: Name of the flow.
        now: Current aware UTC time.

    Returns:
        Identifier of the opened row.
    """
    connection = connect(db_path)
    try:
        return start_run(connection, flow, now=now)
    finally:
        connection.close()


def finish_row(
    db_path: Path,
    run_id: int,
    *,
    report: BatchReport,
    status: str,
    error: str | None = None,
) -> None:
    """Close the running row with the tick counters and outcome.

    Args:
        db_path: Path to the operational database.
        run_id: Identifier returned by :func:`start_row`.
        report: Counters of the tick.
        status: Journal status: ``done``, ``empty`` or ``failed``.
        error: Failure text of a crashed tick, otherwise ``None``.
    """
    connection = connect(db_path)
    try:
        finish_run(
            connection,
            run_id,
            now=datetime.now(UTC),
            status=status,
            taken=report.taken,
            produced=report.produced,
            skipped=report.skipped,
            error=error,
        )
    finally:
        connection.close()


def empty_row(db_path: Path, flow: str, now: datetime) -> None:
    """Write the row of a tick that did no work.

    Args:
        db_path: Path to the operational database.
        flow: Name of the flow.
        now: Current aware UTC time.
    """
    run_id = start_row(db_path, flow, now)
    finish_row(db_path, run_id, report=BatchReport(), status=EMPTY)


__all__ = ["empty_row", "finish_row", "start_row"]
