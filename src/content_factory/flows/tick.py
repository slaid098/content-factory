"""Run journal wiring shared by the server-only supplier tick flows.

Every tick writes one ``flow_runs`` row before it takes work and closes it
after, even when the step raises. An empty queue is a success, not an error:
it closes the row as ``empty`` so the next tick starts from the queue.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from content_factory.db.connection import connect
from content_factory.db.supplier_runs import DONE, EMPTY, FAILED, finish_run, start_run
from content_factory.schemas.supplier.results import BatchReport


@dataclass(frozen=True, slots=True)
class TickResult:
    """Outcome of one journaled tick."""

    report: BatchReport
    status: str
    error: str | None = None

    def code(self) -> str:
        """Return the flow result code of the tick."""
        return "failed" if self.status == FAILED else self.report.code()


def run_tick(
    *,
    flow: str,
    db_path: Path,
    now: datetime,
    work: Callable[[], BatchReport],
) -> TickResult:
    """Run one tick between the start and the finish of its journal row.

    Args:
        flow: Flow name stored in ``flow_runs``.
        db_path: Path to the operational database.
        now: Current aware UTC time of the tick start.
        work: One batch scenario returning its counters.

    Returns:
        The report, the journal status and the failure text, if any.
    """
    run_id = _start(db_path, flow, now)
    report = BatchReport()
    status = FAILED
    error: str | None = None
    try:
        report = work()
        status = EMPTY if report.taken == 0 else DONE
    except Exception as ex:
        error = f"{type(ex).__name__}: {ex}"
        logger.bind(flow=flow, error=ex, error_type=type(ex).__name__).error(
            "Шаг {} упал",
            flow,
        )
    finally:
        _finish(db_path, run_id, report=report, status=status, error=error)
    logger.bind(
        flow=flow,
        taken=report.taken,
        produced=report.produced,
        skipped=report.skipped,
        status=status,
    ).info("Тик {} завершён", flow)
    return TickResult(report=report, status=status, error=error)


def _start(db_path: Path, flow: str, now: datetime) -> int:
    """Open one running row of a flow."""
    connection = connect(db_path)
    try:
        return start_run(connection, flow, now=now)
    finally:
        connection.close()


def _finish(
    db_path: Path,
    run_id: int,
    *,
    report: BatchReport,
    status: str,
    error: str | None,
) -> None:
    """Close the running row with the tick counters and outcome."""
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


__all__ = ["TickResult", "run_tick"]
