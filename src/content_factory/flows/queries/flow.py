"""One tick of the query planning flow: close cycles and open the next one."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from loguru import logger
from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import (
    get_settings,
    load_query_settings,
    prepare_data_dirs,
)
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.supplier_runs import (
    DONE,
    EMPTY,
    FAILED,
    finish_run,
    start_run,
)
from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.supplier import LlmError
from content_factory.flows.shared.pauses import apply_failure
from content_factory.schemas.supplier.policy import FailureAction
from content_factory.schemas.supplier.tick import QueriesOutcome, QueriesTickResult
from content_factory.services.supplier.service import run_queries as run_queries_tick

_FLOW = "queries"
_WORKED = frozenset({QueriesOutcome.STARTED, QueriesOutcome.OPENED})


@flow(name=_FLOW)
def queries() -> str:
    """Run one query planning tick and journal the outcome.

    The flow owns only the tick: it opens the run row, calls the supplier door
    and closes the row with the outcome counters. Closing cycles, analysing
    one closed cycle and opening the next batch live in the capsule; a pause
    of the step is stored in ``flow_state`` and the flow returns instead of
    sleeping. ``prefect.yaml`` runs this deployment every 15 minutes.

    Returns:
        Outcome code: ``enough_stock``, ``paused``, ``cycle_open``,
        ``started``, ``opened``, ``zero_pause`` or ``no_queries``.
    """
    settings = get_settings()
    prepare_data_dirs(settings)
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    query_settings = load_query_settings()
    now = datetime.now(UTC)
    db_path = settings.data_dir / DB_DIR / DB_FILENAME
    run_id = _start_run(settings.data_dir, now)
    try:
        result = run_queries_tick(
            runtime=runtime,
            settings=settings,
            query_settings=query_settings,
            now=now,
        )
    except LlmError as ex:
        action = apply_failure(
            db_path, _FLOW, error=ex, settings=settings, runtime=runtime, now=now
        )
        transient = _transient(action)
        _finish_run(
            settings.data_dir,
            run_id,
            status=EMPTY if transient else FAILED,
            error=None if transient else str(ex),
        )
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "LLM недоступен: цикл не тронут, повтор на следующем тике"
        )
        return "llm_error"
    except SupplierError as ex:
        action = apply_failure(
            db_path, _FLOW, error=ex, settings=settings, runtime=runtime, now=now
        )
        transient = _transient(action)
        _finish_run(
            settings.data_dir,
            run_id,
            status=EMPTY if transient else FAILED,
            error=None if transient else str(ex),
        )
        logger.bind(error=ex, error_type=type(ex).__name__).error("Шаг запросов упал")
        return "supplier_error"
    except Exception as ex:
        _finish_run(settings.data_dir, run_id, status=FAILED, error=type(ex).__name__)
        raise
    _finish_run(
        settings.data_dir,
        run_id,
        status=DONE if result.outcome in _WORKED else EMPTY,
        taken=result.queries,
        produced=1 if result.cycle_id is not None else 0,
    )
    _log(result)
    return result.code()


def _transient(action: FailureAction) -> bool:
    """Return whether the failure retries quietly on the next tick."""
    return action.pause_seconds == 0 and action.alert is None


def _log(result: QueriesTickResult) -> None:
    """Log the tick outcome with the opened cycle, if any."""
    logger.bind(
        outcome=result.outcome.value,
        language=result.language,
        cycle_id=result.cycle_id,
        queries=result.queries,
    ).info("Тик запросов завершён: {}", result.outcome.value)


def _start_run(data_dir: Path, now: datetime) -> int:
    """Open the journal row in its own short-lived connection."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return start_run(connection, _FLOW, now=now)
    finally:
        connection.close()


def _finish_run(
    data_dir: Path,
    run_id: int,
    *,
    status: str,
    taken: int = 0,
    produced: int = 0,
    error: str | None = None,
) -> None:
    """Close the journal row in its own short-lived connection."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        finish_run(
            connection,
            run_id,
            now=datetime.now(UTC),
            status=status,
            taken=taken,
            produced=produced,
            error=error,
        )
    finally:
        connection.close()


__all__ = ["queries"]
