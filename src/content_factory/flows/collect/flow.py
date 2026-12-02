"""One tick of the browser-only collector flow."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from loguru import logger
from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import (
    get_settings,
    load_supplier_settings,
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
from content_factory.services.supplier import collect_window

_FLOW = "collect"


@flow(name=_FLOW)
def collect() -> str:
    """Run one collector window and journal the tick.

    The flow owns only the tick around the window: it opens the run row,
    calls the supplier door and closes the row with the window counters. The
    schedule is not registered in ``prefect.yaml`` yet, so production keeps
    running ``stock_topup`` as before. The journal connection is short-lived
    and does not stay open for the whole browser window.

    Returns:
        Collector outcome code: ``done``, ``enough_stock``, ``no_queries``,
        ``profile_busy``, ``mcp_unavailable``, ``captcha`` or ``deadline``.
    """
    settings = get_settings()
    prepare_data_dirs(settings)
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    now = datetime.now(UTC)
    run_id = _start_run(settings.data_dir, now)
    try:
        result = collect_window(
            runtime=runtime,
            settings=settings,
            supplier_settings=load_supplier_settings(),
            now=now,
        )
    except SupplierError as ex:
        _finish_run(
            settings.data_dir,
            run_id,
            status=FAILED,
            error=str(ex),
        )
        logger.bind(error=ex, error_type=type(ex).__name__).error("Сборщик упал")
        return "supplier_error"
    except Exception as ex:
        _finish_run(
            settings.data_dir,
            run_id,
            status=FAILED,
            error=type(ex).__name__,
        )
        raise
    _finish_run(
        settings.data_dir,
        run_id,
        status=DONE if result.queries_run else EMPTY,
        taken=result.queries_run,
        produced=result.stored,
        skipped=result.skipped,
    )
    logger.bind(
        outcome=result.outcome.value,
        queries_run=result.queries_run,
        stored=result.stored,
        dups=result.dups,
        skipped=result.skipped,
    ).info("Окно сборщика завершено: {}", result.outcome.value)
    return result.outcome.value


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
    skipped: int = 0,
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
            skipped=skipped,
            error=error,
        )
    finally:
        connection.close()


__all__ = ["collect"]
