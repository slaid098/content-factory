"""One tick of the browser-only collector flow."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from loguru import logger
from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import (
    Settings,
    get_settings,
    load_supplier_settings,
    prepare_data_dirs,
)
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.runtime_state import load_state, save_state
from content_factory.db.supplier_runs import DONE, EMPTY, FAILED
from content_factory.exceptions.errors import SupplierError
from content_factory.flows.shared.journal import empty_row, finish_row, start_row
from content_factory.flows.shared.pauses import (
    apply_action,
    apply_failure,
    clear_pause,
    mark_tick_success,
    read_pause,
)
from content_factory.schemas.config.runtime import RuntimeConfig
from content_factory.schemas.supplier.collect import CollectOutcome, CollectResult
from content_factory.schemas.supplier.results import BatchReport
from content_factory.services.supplier import (
    captcha_action,
    clear_captcha,
    record_captcha,
)
from content_factory.services.supplier.alerting import alert
from content_factory.services.supplier.policy import extraction_drift_action
from content_factory.services.supplier.service import collect_window

_FLOW = "collect"


@flow(name=_FLOW)
def collect() -> str:
    """Run one collector window and journal the tick.

    A captcha pauses the collector for an hour and the next one in a row for
    a day; the pause lives in ``flow_state`` and ``runtime_state``, and the
    flow returns instead of sleeping.

    Returns:
        Outcome code: ``paused``, ``captcha_pause``, ``done``,
        ``enough_stock``, ``no_queries``, ``profile_busy``,
        ``mcp_unavailable``, ``captcha``, ``deadline`` or
        ``extraction_drift``.
    """
    settings = get_settings()
    prepare_data_dirs(settings)
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    now = datetime.now(UTC)
    db_path = settings.data_dir / DB_DIR / DB_FILENAME
    pause = _pause_code(db_path, now)
    if pause is not None:
        empty_row(db_path, _FLOW, now)
        return pause

    result = _window(settings, runtime, now, db_path)
    if result is None:
        return "supplier_error"
    _apply_outcome(result, settings=settings, runtime=runtime, db_path=db_path, now=now)
    _log_result(result)
    return result.outcome.value


def _log_result(result: CollectResult) -> None:
    """Log the finished window with its counters."""
    logger.bind(
        outcome=result.outcome.value,
        queries_run=result.queries_run,
        stored=result.stored,
        dups=result.dups,
        skipped=result.skipped,
    ).info("Окно сборщика завершено: {}", result.outcome.value)


def _pause_code(db_path: Path, now: datetime) -> str | None:
    """Return the stored pause code that blocks the collector, if any."""
    if _captcha_pause(db_path, now):
        logger.bind(flow=_FLOW).info("Капча ещё блокирует сборщик")
        return "captcha_pause"
    if read_pause(db_path, _FLOW, now) is not None:
        return "paused"
    return None


def _window(
    settings: Settings,
    runtime: RuntimeConfig,
    now: datetime,
    db_path: Path,
) -> CollectResult | None:
    """Run the window between the journal row and its closing status."""
    run_id = start_row(db_path, _FLOW, now)
    try:
        result = collect_window(
            runtime=runtime,
            settings=settings,
            supplier_settings=load_supplier_settings(),
            now=now,
        )
    except SupplierError as ex:
        finish_row(db_path, run_id, report=BatchReport(), status=FAILED, error=str(ex))
        logger.bind(error=ex, error_type=type(ex).__name__).error("Сборщик упал")
        apply_failure(
            db_path,
            _FLOW,
            error=ex,
            settings=settings,
            runtime=runtime,
            now=now,
        )
        return None
    except Exception as ex:
        finish_row(
            db_path,
            run_id,
            report=BatchReport(),
            status=FAILED,
            error=type(ex).__name__,
        )
        apply_failure(
            db_path,
            _FLOW,
            error=ex,
            settings=settings,
            runtime=runtime,
            now=now,
        )
        raise
    finish_row(
        db_path,
        run_id,
        report=BatchReport(
            taken=result.queries_run,
            produced=result.stored,
            skipped=result.skipped,
        ),
        status=DONE if result.queries_run else EMPTY,
    )
    return result


def _apply_outcome(
    result: CollectResult,
    *,
    settings: Settings,
    runtime: RuntimeConfig,
    db_path: Path,
    now: datetime,
) -> None:
    """Fold the window outcome into the pauses, alerts and runtime state.

    Only a window that carries the original exception reaches the failure
    policy: a query stopped by an unreadable card has no exception to classify
    and must not turn into a synthetic MCP pause.
    """
    if result.outcome is CollectOutcome.CAPTCHA:
        _record_captcha(
            db_path,
            settings=settings,
            runtime=runtime,
            now=now,
            incident_id=result.incident_id,
        )
    elif result.outcome is CollectOutcome.EXTRACTION_DRIFT:
        _alert_extraction_drift(
            db_path,
            settings=settings,
            runtime=runtime,
            now=now,
            incident_id=result.incident_id,
        )
    elif result.outcome is CollectOutcome.DONE:
        _record_recovery(db_path, now)
    elif result.outcome is CollectOutcome.MCP_UNAVAILABLE and result.error is not None:
        apply_failure(
            db_path,
            _FLOW,
            error=result.error,
            settings=settings,
            runtime=runtime,
            now=now,
            incident_id=result.incident_id,
        )


def _alert_extraction_drift(
    db_path: Path,
    *,
    settings: Settings,
    runtime: RuntimeConfig,
    now: datetime,
    incident_id: str | None = None,
) -> None:
    """Report extraction drift without pausing the collector or the queries."""
    logger.bind(incident_id=incident_id).warning(
        "Видимые карточки страницы не извлечены: уведомление без паузы"
    )
    connection = connect(db_path)
    try:
        state = load_state(connection)
        action = extraction_drift_action()
        if action.alert is None:
            return
        header = "Content Factory"
        if incident_id is not None:
            header = f"{header} · инцидент {incident_id}"
        state = alert(
            connection,
            action.alert,
            (
                f"{header}\n"
                f"причина: {action.reason}\n"
                "пауза не ставится, следующий тик повторит запрос"
            ),
            state,
            settings,
            runtime,
            now,
        )
        save_state(connection, state)
    finally:
        connection.close()


def _record_captcha(
    db_path: Path,
    *,
    settings: Settings,
    runtime: RuntimeConfig,
    now: datetime,
    incident_id: str | None = None,
) -> None:
    """Pause the collector and alert with the current captcha streak."""
    connection = connect(db_path)
    try:
        state = load_state(connection)
        action = captcha_action(streak=state.captcha_streak)
        save_state(
            connection,
            record_captcha(state, now=now, pause_seconds=action.pause_seconds),
        )
    finally:
        connection.close()
    apply_action(
        db_path,
        _FLOW,
        action=action,
        settings=settings,
        runtime=runtime,
        now=now,
        incident_id=incident_id,
    )


def _record_recovery(db_path: Path, now: datetime) -> None:
    """Clear the captcha pause after a window that reached the search."""
    connection = connect(db_path)
    try:
        state = load_state(connection)
        fresh = clear_captcha(state)
        if fresh != state:
            save_state(connection, fresh)
    finally:
        connection.close()
    clear_pause(db_path, _FLOW, now)
    mark_tick_success(db_path, _FLOW, now)


def _captcha_pause(db_path: Path, now: datetime) -> bool:
    """Return whether ``runtime_state`` still blocks the collector."""
    connection = connect(db_path)
    try:
        state = load_state(connection)
    finally:
        connection.close()
    blocked = state.captcha_blocked_until
    return blocked is not None and now < blocked


__all__ = ["collect"]
