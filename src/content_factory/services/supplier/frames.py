"""Frame extraction and Clef check of downloaded supplier videos.

A downloaded file is checked by three frames: the start, the middle and the
end. Clef scores every frame and the highest score decides. A rejected file
leaves the stock for quarantine before its row is marked rejected. When Clef
itself is unavailable the download flow returns the video to the queue instead
of rejecting it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from content_factory.config.settings import ClassifierSettings
from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.supplier import LlmError
from content_factory.exceptions.titles import TitleError
from content_factory.schemas.supplier.results import FrameBatch, Verdict
from content_factory.schemas.supplier.settings import SupplierConfig
from content_factory.schemas.supplier.video import (
    STATUS_APPROVED,
    STATUS_DOWNLOADED,
    STATUS_REJECTED,
    DownloadedVideo,
)
from content_factory.services.supplier.classifier import classify_frames
from content_factory.services.supplier.quarantine import quarantine_path
from content_factory.services.supplier.repository import Repository
from content_factory.services.titles import extract_frames

FRAME_CHECK_UNAVAILABLE = "frame_check_unavailable"


@dataclass(frozen=True, slots=True)
class _FrameCheck:
    """One frame check: a rejection reason or a retry marker."""

    reason: str | None = None
    retry: bool = False


def extract(item: DownloadedVideo, repo: Repository) -> tuple[bytes, ...]:
    """Extract frames of one downloaded video, treating a failure as no frames."""
    try:
        return extract_frames(Path(item.path), repo.video_duration(item.video.video_id))
    except TitleError as ex:
        logger.bind(
            video_id=item.video.video_id,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось извлечь кадры {}", item.video.video_id)
        return ()


def frame_reason(verdict: Verdict) -> str | None:
    """Map the frame verdict to the first rejection reason."""
    if verdict.children:
        return "frame_children"
    if verdict.teenagers:
        return "frame_teenagers"
    if verdict.nudity:
        return "frame_nudity"
    return None


def frame_check(
    repo: Repository,
    item: DownloadedVideo,
    settings: ClassifierSettings,
) -> _FrameCheck:
    """Check the frames of one item and classify the outcome.

    Args:
        repo: Repository with the stored video duration.
        item: Downloaded video to check.
        settings: Classifier settings with the Clef model.

    Returns:
        A rejection reason, a retry marker when Clef is unavailable, or an
        empty check when the frames pass.
    """
    frames = extract(item, repo)
    if not frames:
        return _FrameCheck(reason=FRAME_CHECK_UNAVAILABLE)
    try:
        verdict = classify_frames(frames, settings)
    except LlmError as ex:
        logger.bind(
            video_id=item.video.video_id,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось проверить кадры {}", item.video.video_id)
        return _FrameCheck(retry=True)
    return _FrameCheck(reason=frame_reason(verdict))


def quarantine_file(cfg: SupplierConfig, path: Path) -> Path | None:
    """Move a file outside the content root so the stock never sees it."""
    destination = quarantine_path(cfg.db_path, cfg.language, path.name)
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        path.replace(destination)
    except OSError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).error(
            "Не удалось перенести {} в карантин",
            path,
        )
        return None
    return destination


def discard_download(
    cfg: SupplierConfig,
    repo: Repository,
    item: DownloadedVideo,
    *,
    status: str,
    reason: str | None,
    owner: str | None = None,
) -> None:
    """Remove the file from the stock, then write the row outcome.

    A rejected file is moved to quarantine outside the content root; when the
    move fails it is deleted. When neither works the database row stays
    untouched and the run fails, so the next tick can retry instead of
    silently serving the file.

    Args:
        cfg: Supplier settings with the content root.
        repo: Repository of the download row.
        item: Downloaded video to discard or requeue.
        status: New video status: ``rejected`` or ``approved``.
        reason: Machine-readable rejection reason; ``None`` on requeue.
        owner: Lease owner of the download tick; ``None`` keeps the legacy
            unleased write.
    """
    path = Path(item.path)
    quarantined: Path | None = quarantine_file(cfg, path) if path.exists() else None
    if quarantined is None and path.exists():
        try:
            path.unlink()
        except OSError as ex:
            logger.bind(
                video_id=item.video.video_id,
                error=ex,
                error_type=type(ex).__name__,
            ).warning("Не удалось удалить файл {}", path)
    if path.exists():
        logger.bind(video_id=item.video.video_id, path=path).error(
            "Файл {} остался в стоке: видео {} не помечено отклонённым",
            path,
            item.video.video_id,
        )
        raise SupplierError(f"не удалось убрать файл {path} из стока")
    try:
        repo.remove_download(
            item.video.video_id,
            reason,
            status=status,
            owner=owner,
            expected_status=STATUS_DOWNLOADED,
        )
    except SupplierError as ex:
        logger.bind(
            video_id=item.video.video_id,
            error=ex,
            error_type=type(ex).__name__,
        ).error("Не удалось удалить скачивание {}", item.video.video_id)
    if status == STATUS_APPROVED:
        logger.bind(video_id=item.video.video_id).info(
            "Видео {} возвращено в очередь: кадры недоступны",
            item.video.video_id,
        )
    elif quarantined is None:
        logger.bind(video_id=item.video.video_id, reason=reason).info(
            "Видео {} удалено: {}",
            item.video.video_id,
            reason,
        )
    else:
        logger.bind(video_id=item.video.video_id, reason=reason).info(
            "Видео {} убрано из стока в карантин {}: {}",
            item.video.video_id,
            quarantined,
            reason,
        )


def check_downloaded(
    cfg: SupplierConfig,
    repo: Repository,
    items: Sequence[DownloadedVideo],
    settings: ClassifierSettings,
    *,
    requeue_unavailable: bool = False,
    owner: str | None = None,
) -> FrameBatch:
    """Check frames of downloaded videos and remove every rejected one.

    Args:
        cfg: Supplier settings with the content root.
        repo: Repository of downloads and videos.
        items: Downloaded videos of one language.
        settings: Classifier settings with the Clef model.
        requeue_unavailable: Return a video to the queue when Clef cannot
            answer; otherwise such a video is rejected as unavailable.
        owner: Lease owner of the download tick; ``None`` keeps the legacy
            unleased write.

    Returns:
        Counters of rejected files and files returned to the queue.
    """
    rejected = 0
    retried = 0
    for item in items:
        check = frame_check(repo, item, settings)
        if check.retry and requeue_unavailable:
            discard_download(
                cfg,
                repo,
                item,
                status=STATUS_APPROVED,
                reason=None,
                owner=owner,
            )
            retried += 1
            continue
        reason = FRAME_CHECK_UNAVAILABLE if check.retry else check.reason
        if reason is None:
            continue
        discard_download(
            cfg,
            repo,
            item,
            status=STATUS_REJECTED,
            reason=reason,
            owner=owner,
        )
        rejected += 1
    return FrameBatch(rejected=rejected, retried=retried)


__all__ = [
    "FRAME_CHECK_UNAVAILABLE",
    "check_downloaded",
    "discard_download",
    "extract",
    "frame_check",
    "frame_reason",
    "quarantine_file",
]
