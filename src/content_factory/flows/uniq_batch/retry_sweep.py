"""Close uniq retry runs of the previous tick before a new one starts."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import generator_runs
from content_factory.db.connection import connect
from content_factory.db.lock import UNIQ_LOCK, lock_path, try_acquire
from content_factory.schemas.generator.journal import RUN_KIND_UNIQ
from content_factory.schemas.generator.run import RunStatus

if TYPE_CHECKING:
    from collections.abc import Sequence

    from content_factory.config.settings import GeneratorSettings

_RETRY_SUPERSEDED = "retry_superseded"
_RUN_FILENAME = "run.json"


def supersede_retry_runs(data_dir: Path, settings: GeneratorSettings) -> int:
    """Close uniq retry runs of the previous tick before a new one starts.

    A retry run is not resumable work: its items and claims stay in the retry
    pool, and the next tick renders them under a fresh run id. The old run row
    is terminal only for itself: the item, its claim and the step guard are
    untouched, so a superseded run is neither a failure nor a reason to pause.

    The sweep holds the uniq lock for a moment. A busy lock means another uniq
    tick is already running; it swept at its own start, so this call skips.

    Args:
        data_dir: Root ``app_data`` directory.
        settings: Generator settings that name the uniq output root.

    Returns:
        Number of runs closed as superseded.
    """
    lock = try_acquire(lock_path(data_dir / DB_DIR, UNIQ_LOCK))
    if lock is None:
        return 0
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
        try:
            stale = [
                run
                for run in generator_runs.list_unfinished_runs(connection, run_kind=RUN_KIND_UNIQ)
                if run.status == generator_runs.RETRY
            ]
            moment = datetime.now(UTC).isoformat()
            for run in stale:
                generator_runs.finish_run(
                    connection,
                    run.run_id,
                    generator_runs.FAILED,
                    error=_RETRY_SUPERSEDED,
                    now=moment,
                )
            connection.commit()
        finally:
            connection.close()
    finally:
        lock.release()
    _sync_run_reports(settings.uniq_output_dir, stale)
    for run in stale:
        logger.bind(flow="uniq_batch", run_id=run.run_id).warning(
            "Uniq закрывает retry-run предыдущего тика: items ждут новый run"
        )
    return len(stale)


def _sync_run_reports(root: Path, runs: Sequence[generator_runs.GeneratorRunRow]) -> None:
    """Mark the stored ``run.json`` of superseded runs terminal.

    The report has no field for the run reason, so only its status and finish
    moment change. Items keep their retry status: the next run owns them.
    """
    finished_at = datetime.now(UTC).isoformat()
    for run in runs:
        for path in root.glob(f"*/*/{run.run_id}/{_RUN_FILENAME}"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as ex:
                logger.bind(run_id=run.run_id, path=str(path), error=str(ex)).warning(
                    "run.json вытесненного retry-рана не прочитан"
                )
                continue
            if not isinstance(payload, dict):
                continue
            payload["status"] = RunStatus.FAILED.value
            payload["finished_at"] = finished_at
            temporary = path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            temporary.replace(path)
