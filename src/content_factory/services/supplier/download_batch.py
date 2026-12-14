"""Server-only download tick: descriptions, files, frames and stock deficit.

The tick plans the stock deficit before the claim and leases only ``approved``
rows of languages that still need production. A saturated language keeps its
rows in the queue and is not counted as work of the tick. The description gate
runs on the leased rows right before the download, so a text rejection cannot
race with a parallel tick. Downloaded files pass the frame gate; a rejected
file leaves the stock, and a video whose frames could not be checked returns
to the queue for the next tick. A row whose source link is gone is rejected as
``broken_link`` and counted in the report for the download pause.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from loguru import logger

from content_factory.config.settings import ClassifierSettings, SupplierSettings
from content_factory.constants import CONTENT_DIR, DB_DIR, DB_FILENAME
from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.supplier import LlmError
from content_factory.schemas.config.runtime import RuntimeConfig
from content_factory.schemas.supplier.results import BatchReport
from content_factory.schemas.supplier.settings import SupplierConfig
from content_factory.schemas.supplier.video import (
    STATUS_APPROVED,
    STATUS_DOWNLOADED,
    QueuedVideo,
    Video,
)
from content_factory.services.catalog import general_languages
from content_factory.services.planner.service import plan_production
from content_factory.services.stock.service import count_general_stock
from content_factory.services.supplier.batch import (
    LeasedSink,
    build_report,
    group_by_language,
    language_config,
    lease_ttl,
)
from content_factory.services.supplier.descriptions import (
    description_reason,
    resolve_classifier,
)
from content_factory.services.supplier.downloader import download_videos
from content_factory.services.supplier.frames import check_downloaded
from content_factory.services.supplier.repository import Repository


def _description_pass(
    cfg: SupplierConfig,
    repo: Repository,
    rows: Sequence[QueuedVideo],
    classifier: ClassifierSettings,
    *,
    owner: str,
    deadline: float,
) -> list[Video]:
    """Run the description gate on claimed approved rows.

    A rejected row is written under the lease and is not downloaded. When the
    model is unavailable the row stays approved and is retried by the next
    tick instead of being downloaded unchecked. When the deadline passes the
    rest of the batch stays approved and is released by ``finally``.
    """
    selected: list[Video] = []
    for row in rows:
        if time.monotonic() >= deadline:
            break
        video = row.video
        try:
            reason = description_reason(cfg, video, classifier)
        except LlmError as ex:
            logger.bind(
                video_id=video.video_id,
                error=ex,
                error_type=type(ex).__name__,
            ).warning("Не удалось проверить описание {}: скачивание отложено", video.video_id)
            continue
        if reason is None:
            selected.append(video)
            continue
        try:
            repo.save_rejection(
                video,
                reason,
                owner=owner,
                expected_status=STATUS_APPROVED,
            )
        except SupplierError as ex:
            logger.bind(
                video_id=video.video_id,
                error=ex,
                error_type=type(ex).__name__,
            ).error("Не удалось сохранить отказ {}: скачивание отложено", video.video_id)
            continue
        logger.bind(video_id=video.video_id, reason=reason).info(
            "Видео {} отклонено: {}",
            video.video_id,
            reason,
        )
    return selected


def _download_language(
    cfg: SupplierConfig,
    repo: Repository,
    rows: Sequence[QueuedVideo],
    *,
    amount: int,
    sink: LeasedSink,
    classifier_settings: ClassifierSettings | None,
    owner: str,
    deadline: float,
) -> int:
    """Download one language batch after the description and frame gates.

    A row rejected by the description gate is not downloaded; an unavailable
    model keeps it approved for the next tick. Frames are checked only when
    the classifier is enabled, so a disabled gate never sends files to Clef.

    Returns:
        Rows rejected because their source link is gone.
    """
    classifier, enabled = resolve_classifier(classifier_settings, cfg.language)
    batch = rows[:amount]
    videos = (
        _description_pass(cfg, repo, batch, classifier, owner=owner, deadline=deadline)
        if enabled
        else [row.video for row in batch]
    )
    if not videos or time.monotonic() >= deadline:
        return 0
    result = download_videos(cfg, videos, sink, limit=amount)
    if enabled and result.downloaded:
        check_downloaded(
            cfg,
            repo,
            result.downloaded,
            classifier,
            requeue_unavailable=True,
            owner=owner,
        )
    return result.broken


def download_batch(
    *,
    data_dir: Path,
    runtime: RuntimeConfig,
    supplier_settings: SupplierSettings,
    now: datetime,
    owner: str,
    classifier_settings: ClassifierSettings | None = None,
    deadline: float | None = None,
) -> BatchReport:
    """Download one batch of approved videos and return the tick counters.

    Languages are planned from the current general stock, so a row of a
    language that already reached its target is not downloaded. The
    description gate runs before the files; the frame check runs right after
    the download: a rejected file leaves the stock, an unavailable Clef
    returns the video to the approved queue.

    Args:
        data_dir: Root ``app_data`` directory.
        runtime: Runtime limits, including the download batch and tick
            duration.
        supplier_settings: Supplier environment settings for the per-language
            config.
        now: Current aware UTC time used by the lease.
        owner: Identifier of this tick; only its own rows are released.
        classifier_settings: Text and frame classifier settings; ``None``
            reads the environment.
        deadline: Monotonic deadline; ``None`` uses ``runtime.run.max_duration``
            from now.

    Returns:
        Counters of taken, produced, skipped and failed rows.
    """
    db_path = data_dir / DB_DIR / DB_FILENAME
    repo = Repository(db_path)
    languages = general_languages(data_dir)
    counts = count_general_stock(data_dir / CONTENT_DIR, languages)
    plan = plan_production(counts, languages, runtime.run.batch)
    if not plan:
        logger.bind(counts=counts).info("Остатки на цели, строки скачивания не арендуются")
        return BatchReport()
    claimed = repo.claim(
        STATUS_APPROVED,
        limit=runtime.download.max,
        owner=owner,
        now=now,
        ttl=lease_ttl(runtime),
        languages=tuple(plan),
    )
    if not claimed:
        return BatchReport()

    ids = [item.video_id for item in claimed]
    try:
        queued = repo.queued_videos(ids)
        sink = LeasedSink(repo, owner, STATUS_APPROVED)
        end = deadline if deadline is not None else time.monotonic() + runtime.run.max_duration
        broken = 0
        for language, rows in group_by_language(queued).items():
            amount = plan.get(language, 0)
            if amount <= 0:
                continue
            if time.monotonic() >= end:
                break
            cfg = language_config(data_dir, runtime, supplier_settings, db_path, language)
            broken += _download_language(
                cfg,
                repo,
                rows,
                amount=amount,
                sink=sink,
                classifier_settings=classifier_settings,
                owner=owner,
                deadline=end,
            )
        report = build_report(repo, ids, produced=(STATUS_DOWNLOADED,))
        return replace(report, broken=broken)
    finally:
        repo.release(ids, owner=owner)


__all__ = ["download_batch"]
