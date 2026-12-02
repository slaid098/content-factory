"""Server-only download flow: files, frames and stock deficit.

One tick leases ``approved`` rows, checks the language deficit, downloads the
files, checks three frames with Clef and writes the run journal. The flow
never opens BitBrowser: the browser belongs to the collector flow only.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from loguru import logger
from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import (
    get_settings,
    load_supplier_settings,
    prepare_data_dirs,
)
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.flows.shared.pauses import record_production
from content_factory.flows.shared.tick import run_tick
from content_factory.services.supplier import (
    QUARANTINE_MAX_AGE_SECONDS,
    sweep_quarantine,
)
from content_factory.services.supplier.service import download_batch as run_download_batch

_FLOW = "download"


@flow(name="download")
def download_batch() -> str:
    """Выполнить один тик скачивания и вернуть код исхода."""
    settings = get_settings()
    prepare_data_dirs(settings)
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    supplier_settings = load_supplier_settings()
    now = datetime.now(UTC)
    db_path = settings.data_dir / DB_DIR / DB_FILENAME
    _sweep_quarantine(db_path, now)
    result = run_tick(
        flow=_FLOW,
        db_path=db_path,
        now=now,
        settings=settings,
        runtime=runtime,
        work=lambda: run_download_batch(
            data_dir=settings.data_dir,
            runtime=runtime,
            supplier_settings=supplier_settings,
            now=now,
            owner=f"{_FLOW}:{uuid4().hex}",
        ),
    )
    if result.report.taken > 0:
        record_production(db_path, produced=result.report.produced, now=now)
    return result.code()


def _sweep_quarantine(db_path: Path, now: datetime) -> None:
    """Remove old quarantine files without failing the tick."""
    try:
        files, freed = sweep_quarantine(
            db_path,
            now=time.time(),
            max_age_seconds=QUARANTINE_MAX_AGE_SECONDS,
        )
    except Exception as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning("Уборка карантина не удалась")
        return
    if files:
        logger.bind(files=files, bytes=freed).info(
            "Карантин: удалено {} файлов, {} байт",
            files,
            freed,
        )


__all__ = ["download_batch"]
