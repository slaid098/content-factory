"""Server-only filter tick: metadata checks of found videos.

The tick claims a batch of ``found`` rows, checks their metadata over HTTP and
releases the rest. It never opens BitBrowser: the browser belongs to the
collector flow only. The description gate runs in the download tick, right
before a file is taken.
"""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from content_factory.config.settings import SupplierSettings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.schemas.config.runtime import RuntimeConfig
from content_factory.schemas.supplier.ports import ProbeFn
from content_factory.schemas.supplier.results import BatchReport
from content_factory.schemas.supplier.video import (
    STATUS_APPROVED,
    STATUS_FAILED,
    STATUS_FOUND,
    STATUS_REJECTED,
)
from content_factory.services.supplier.batch import (
    LeasedSink,
    build_report,
    group_by_language,
    language_config,
    lease_ttl,
)
from content_factory.services.supplier.filter import filter_videos
from content_factory.services.supplier.repository import Repository


def filter_batch(
    *,
    data_dir: Path,
    runtime: RuntimeConfig,
    supplier_settings: SupplierSettings,
    now: datetime,
    owner: str,
    probe: ProbeFn | None = None,
    deadline: float | None = None,
) -> BatchReport:
    """Check one batch of found videos and return the tick counters.

    Rows are leased before the work starts, so a parallel tick cannot take
    them. A row that keeps its ``found`` status (a network error, an expired
    deadline) returns to the queue when the lease is released; the next tick
    retries it.

    Args:
        data_dir: Root ``app_data`` directory.
        runtime: Runtime limits, including the filter batch and tick duration.
        supplier_settings: Supplier environment settings for the metadata HTTP
            probe and the per-language config.
        now: Current aware UTC time used by the lease.
        owner: Identifier of this tick; only its own rows are released.
        probe: Optional metadata loader, in tests; ``None`` uses HTTP.
        deadline: Monotonic deadline; ``None`` uses ``runtime.run.max_duration``
            from now.

    Returns:
        Counters of taken, produced, skipped and failed rows.
    """
    db_path = data_dir / DB_DIR / DB_FILENAME
    repo = Repository(db_path)
    claimed = repo.claim(
        STATUS_FOUND,
        limit=runtime.filter.max,
        owner=owner,
        now=now,
        ttl=lease_ttl(runtime),
    )
    if not claimed:
        return BatchReport()

    ids = [item.video_id for item in claimed]
    try:
        queued = repo.queued_videos(ids)
        sink = LeasedSink(repo, owner, STATUS_FOUND)
        end = deadline if deadline is not None else time.monotonic() + runtime.run.max_duration
        broken = 0
        for language, rows in group_by_language(queued).items():
            if time.monotonic() >= end:
                break
            cfg = language_config(data_dir, runtime, supplier_settings, db_path, language)
            outcome = filter_videos(
                cfg,
                [row.video for row in rows],
                repo.decided_video_ids(),
                repo.used_authors(),
                sink,
                probe=probe,
                deadline=end,
            )
            broken += outcome.broken
        report = build_report(
            repo,
            ids,
            produced=(STATUS_APPROVED, STATUS_REJECTED, STATUS_FAILED),
            failed=(STATUS_FAILED,),
        )
        return replace(report, broken=broken)
    finally:
        repo.release(ids, owner=owner)


__all__ = ["filter_batch"]
