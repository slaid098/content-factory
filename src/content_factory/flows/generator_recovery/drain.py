"""Drain of unfinished legacy generation runs during server recovery."""

from __future__ import annotations

from typing import TYPE_CHECKING

from loguru import logger

from content_factory.db import generator_runs

if TYPE_CHECKING:
    from content_factory.db.connection import Connection


def drain_legacy_runs(connection: Connection, now: str) -> int:
    """Close unfinished legacy generation runs so their servers are released.

    The legacy batch is retired and no tick resumes its runs, so an open row
    would reserve its rented server forever. Closing the row keeps the history
    and hands the server to the usual orphan grace; a failed teardown still
    keeps the journal row for the next pass. Runs of the recipe/supplier path
    live in ``production_items`` with a lease and are never closed here.

    Args:
        connection: Open connection to the operational database.
        now: ISO 8601 moment of the pass.

    Returns:
        Number of runs closed by this pass.
    """
    drained = 0
    for run in generator_runs.list_unfinished_runs(connection):
        generator_runs.finish_run(
            connection,
            run.run_id,
            generator_runs.FAILED,
            now=now,
            error="legacy-генерация снята: незавершённый ран не возобновляется",
        )
        connection.commit()
        drained += 1
        logger.bind(run_id=run.run_id).warning(
            f"Восстановление: незавершённый legacy-ран {run.run_id} закрыт, "
            f"его сервер освобождён без возобновления генерации"
        )
    return drained


__all__ = ["drain_legacy_runs"]
