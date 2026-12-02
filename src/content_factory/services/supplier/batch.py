"""Shared helpers of the server-only supplier batch scenarios.

A tick claims a bounded batch of queue rows, works without a browser and
leaves the rest for the next tick. The lease lives longer than one tick so a
slow run keeps its rows, and it expires after a crash so the queue recovers.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from pathlib import Path

from content_factory.config.settings import SupplierSettings, build_supplier_config
from content_factory.constants import CONTENT_DIR
from content_factory.schemas.config.runtime import RuntimeConfig
from content_factory.schemas.supplier.results import BatchReport
from content_factory.schemas.supplier.settings import SupplierConfig
from content_factory.schemas.supplier.video import QueuedVideo
from content_factory.services.supplier.repository import Repository

_GENERAL_NICHE = "general"
_LEASE_TTL_FACTOR = 2


def lease_ttl(runtime: RuntimeConfig) -> float:
    """Return the lease length of one batch tick in seconds.

    Twice the tick duration keeps a live tick away from a parallel one while
    a crashed tick returns its rows to the queue within two ticks.
    """
    return runtime.run.max_duration * _LEASE_TTL_FACTOR


def language_config(
    data_dir: Path,
    runtime: RuntimeConfig,
    supplier_settings: SupplierSettings,
    db_path: Path,
    language: str,
) -> SupplierConfig:
    """Build the supplier settings of one language of the General niche."""
    return build_supplier_config(
        supplier_settings,
        runtime,
        db_path=db_path,
        content_dir=data_dir / CONTENT_DIR / _GENERAL_NICHE / language,
        language=language,
    )


def group_by_language(rows: Iterable[QueuedVideo]) -> dict[str, list[QueuedVideo]]:
    """Group queue rows by language, keeping the claim order inside a group."""
    groups: dict[str, list[QueuedVideo]] = {}
    for row in rows:
        groups.setdefault(row.video.language, []).append(row)
    return groups


def build_report(
    repo: Repository,
    video_ids: Iterable[str],
    *,
    produced: Collection[str],
    failed: Collection[str] = (),
) -> BatchReport:
    """Read final statuses of claimed rows and build the tick report.

    Args:
        repo: Repository of the claimed rows.
        video_ids: Rows claimed by the tick.
        produced: Statuses that count as a result of this step.
        failed: Statuses that mean a permanent row failure.

    Returns:
        Counters of taken, produced, skipped and failed rows.
    """
    ids = tuple(video_ids)
    rows = repo.queued_videos(ids)
    resolved = sum(1 for row in rows if row.status in produced)
    permanent = sum(1 for row in rows if row.status in failed)
    return BatchReport(
        taken=len(ids),
        produced=resolved,
        skipped=len(ids) - resolved,
        failed=permanent,
    )
