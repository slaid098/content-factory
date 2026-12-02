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
from content_factory.schemas.supplier.results import BatchReport, FilterDecision
from content_factory.schemas.supplier.settings import SupplierConfig
from content_factory.schemas.supplier.video import (
    STATUS_APPROVED,
    DownloadedVideo,
    QueuedVideo,
    Video,
    VideoMetadata,
)
from content_factory.services.supplier.repository import Repository

_GENERAL_NICHE = "general"
_LEASE_TTL_FACTOR = 2


class LeasedSink:
    """Repository writes of one leased queue status.

    The sink implements the filter and download protocols and passes the
    lease owner plus the status the tick saw. A tick that lost its lease
    updates nothing and raises ``SupplierError``, so it cannot overwrite a
    newer result of another tick.
    """

    def __init__(self, repo: Repository, owner: str, status: str) -> None:
        """Bind the sink to one tick, its lease owner and queue status."""
        self._repo = repo
        self._owner = owner
        self._status = status

    def save_decision(
        self,
        video: Video,
        metadata: VideoMetadata,
        decision: FilterDecision,
    ) -> None:
        """Save metadata and the decision under the tick lease."""
        self._repo.save_decision(
            video,
            metadata,
            decision,
            owner=self._owner,
            expected_status=self._status,
        )

    def save_rejection(self, video: Video, reason: str) -> None:
        """Save a rejection under the tick lease and expected status."""
        self._repo.save_rejection(
            video,
            reason,
            owner=self._owner,
            expected_status=self._status,
        )

    def save_failure(self, video: Video, reason: str) -> None:
        """Save a metadata failure under the tick lease."""
        self._repo.save_failure(
            video,
            reason,
            owner=self._owner,
            expected_status=self._status,
        )

    def has_sha256(self, sha256: str) -> bool:
        """Return whether a file with this hash is already stored."""
        return self._repo.has_sha256(sha256)

    def save_download(self, item: DownloadedVideo) -> None:
        """Save a download of an approved row under the tick lease."""
        self._repo.save_download(
            item,
            owner=self._owner,
            expected_status=STATUS_APPROVED,
        )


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


__all__ = [
    "LeasedSink",
    "build_report",
    "group_by_language",
    "language_config",
    "lease_ttl",
]
