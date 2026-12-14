"""Hourly cleanup of expired delivery archives and content manifests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from loguru import logger

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect, db_exists
from content_factory.db.errors import DatabaseError
from content_factory.db.manifest import purge_expired
from content_factory.services.delivery.jobs import mark_interrupted_jobs
from content_factory.services.delivery.service import cleanup_expired_archives

ARCHIVE_CLEANUP_JOB_ID = "delivery-archive-cleanup"
CONTENT_MANIFEST_CLEANUP_JOB_ID = "content-manifest-cleanup"


def create_cleanup_scheduler(data_dir: Path, retention_hours: int) -> AsyncIOScheduler:
    """Build the scheduler that removes expired archives every hour.

    The same hourly tick also drops content manifests past their retention
    deadline; the provenance table outlives the stock rows it describes.

    Args:
        data_dir: Root of the runtime data directory.
        retention_hours: Archive lifetime passed to the cleanup function.

    Returns:
        A configured scheduler; the caller starts and stops it with the app.
    """
    scheduler = AsyncIOScheduler(timezone=UTC)
    scheduler.add_job(
        cleanup_expired_archives,
        trigger=CronTrigger(minute=0, timezone=UTC),
        args=[data_dir, retention_hours],
        id=ARCHIVE_CLEANUP_JOB_ID,
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.add_job(
        cleanup_expired_manifests,
        trigger=CronTrigger(minute=0, timezone=UTC),
        args=[data_dir],
        id=CONTENT_MANIFEST_CLEANUP_JOB_ID,
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    return scheduler


def cleanup_expired_manifests(
    data_dir: Path,
    *,
    now: datetime | None = None,
) -> int:
    """Delete content manifests older than their retention deadline.

    Cleanup is best effort: a missing database, a busy lock or a read error is
    logged and never stops the API.

    Args:
        data_dir: Root of the runtime data directory.
        now: Moment used for the comparison; defaults to UTC now.

    Returns:
        Number of removed manifest rows.
    """
    db_path = data_dir / DB_DIR / DB_FILENAME
    if not db_exists(db_path):
        return 0
    try:
        connection = connect(db_path)
        try:
            removed = purge_expired(connection, now=now)
            connection.commit()
        finally:
            connection.close()
    except (OSError, DatabaseError) as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось очистить манифесты контента"
        )
        return 0
    logger.bind(removed=removed).info("Очистка манифестов контента: удалено {}", removed)
    return removed


def run_startup_cleanup(data_dir: Path, retention_hours: int) -> None:
    """Remove expired archives, manifests and fail jobs left by a restart."""
    cleanup_expired_archives(data_dir, retention_hours)
    cleanup_expired_manifests(data_dir)
    mark_interrupted_jobs(data_dir)
