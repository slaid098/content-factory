"""Server-only download flow: files, frames and stock deficit.

One tick leases ``approved`` rows, checks the language deficit, downloads the
files, checks three frames with Clef and writes the run journal. The flow
never opens BitBrowser: the browser belongs to the collector flow only.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import (
    get_settings,
    load_supplier_settings,
    prepare_data_dirs,
)
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.flows.tick import run_tick
from content_factory.services.supplier import download_batch as run_download_batch

_FLOW = "download"


@flow(name="download")
def download_batch() -> str:
    """Выполнить один тик скачивания и вернуть код исхода."""
    settings = get_settings()
    prepare_data_dirs(settings)
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    supplier_settings = load_supplier_settings()
    now = datetime.now(UTC)
    return run_tick(
        flow=_FLOW,
        db_path=settings.data_dir / DB_DIR / DB_FILENAME,
        now=now,
        work=lambda: run_download_batch(
            data_dir=settings.data_dir,
            runtime=runtime,
            supplier_settings=supplier_settings,
            now=now,
            owner=f"{_FLOW}:{uuid4().hex}",
        ),
    ).code()


__all__ = ["download_batch"]
