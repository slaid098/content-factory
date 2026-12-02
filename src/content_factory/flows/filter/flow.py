"""Server-only filter flow: one metadata tick without a browser.

One tick leases ``found`` rows, checks their metadata and description, writes
the run journal and releases the rows it did not process. The flow never
opens BitBrowser: the browser belongs to the collector flow only.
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
from content_factory.flows.shared.tick import run_tick
from content_factory.services.supplier.service import filter_batch as run_filter_batch

_FLOW = "filter"


@flow(name="filter")
def filter_batch() -> str:
    """Выполнить один тик фильтра и вернуть код исхода."""
    settings = get_settings()
    prepare_data_dirs(settings)
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    supplier_settings = load_supplier_settings()
    now = datetime.now(UTC)
    return run_tick(
        flow=_FLOW,
        db_path=settings.data_dir / DB_DIR / DB_FILENAME,
        now=now,
        settings=settings,
        runtime=runtime,
        work=lambda: run_filter_batch(
            data_dir=settings.data_dir,
            runtime=runtime,
            supplier_settings=supplier_settings,
            now=now,
            owner=f"{_FLOW}:{uuid4().hex}",
        ),
    ).code()


__all__ = ["filter_batch"]
