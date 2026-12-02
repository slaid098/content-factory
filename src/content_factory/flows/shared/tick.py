"""Tick orchestration shared by the supplier flows.

Every tick writes one ``flow_runs`` row before it takes work and closes it
after, even when the step raises. An empty queue is a success, not an error:
it closes the row as ``empty`` so the next tick starts from the queue. A step
that is paused in ``flow_state`` writes the same empty row and returns without
work. Pause and alert writes live in :mod:`pauses`; the flow never sleeps.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from loguru import logger

from content_factory.config.settings import Settings
from content_factory.db.supplier_runs import DONE, EMPTY, FAILED
from content_factory.flows.shared.journal import empty_row, finish_row, start_row
from content_factory.flows.shared.pauses import (
    apply_action,
    apply_failure,
    mark_tick_success,
    read_pause,
)
from content_factory.schemas.config.runtime import RuntimeConfig
from content_factory.schemas.supplier.results import BatchReport
from content_factory.schemas.supplier.runtime import FlowState
from content_factory.schemas.supplier.tick import TickResult
from content_factory.services.supplier import broken_link_action

_BROKEN_LINK_FLOW = "download"


def run_tick(
    *,
    flow: str,
    db_path: Path,
    now: datetime,
    work: Callable[[], BatchReport],
    settings: Settings,
    runtime: RuntimeConfig,
) -> TickResult:
    """Run one tick between the start and the finish of its journal row.

    Args:
        flow: Flow name stored in ``flow_runs`` and ``flow_state``.
        db_path: Path to the operational database.
        now: Current aware UTC time of the tick start.
        work: One batch scenario returning its counters.
        settings: Settings with the data root and the alert chat.
        runtime: Runtime limits with the tick interval and alert cooldown.

    Returns:
        The report, the journal status and the failure text, if any.
    """
    paused = read_pause(db_path, flow, now)
    if paused is not None:
        _journal_paused(db_path, flow, now, paused)
        return TickResult(report=BatchReport(), status=EMPTY, paused=True)

    run_id = start_row(db_path, flow, now)
    report = BatchReport()
    status = FAILED
    error: str | None = None
    failure: Exception | None = None
    try:
        report = work()
        status = EMPTY if report.taken == 0 else DONE
    except Exception as ex:
        error = f"{type(ex).__name__}: {ex}"
        failure = ex
        logger.bind(flow=flow, error=ex, error_type=type(ex).__name__).error(
            "Шаг {} упал",
            flow,
        )
    finally:
        finish_row(db_path, run_id, report=report, status=status, error=error)

    if failure is not None:
        apply_failure(
            db_path,
            flow,
            error=failure,
            settings=settings,
            runtime=runtime,
            now=now,
        )
    if report.produced > 0:
        mark_tick_success(db_path, flow, now)
    if report.broken > 0:
        action = broken_link_action(broken=report.broken, wave=report.taken)
        if action is not None:
            apply_action(
                db_path,
                _BROKEN_LINK_FLOW,
                action=action,
                settings=settings,
                runtime=runtime,
                now=now,
            )
    logger.bind(
        flow=flow,
        taken=report.taken,
        produced=report.produced,
        skipped=report.skipped,
        status=status,
    ).info("Тик {} завершён", flow)
    return TickResult(report=report, status=status, error=error)


def _journal_paused(
    db_path: Path,
    flow: str,
    now: datetime,
    state: FlowState,
) -> None:
    """Write the empty row of a paused tick and log its end."""
    empty_row(db_path, flow, now)
    logger.bind(flow=flow, paused_until=state.paused_until).info(
        "Тик {} на паузе до {}",
        flow,
        state.paused_until,
    )
