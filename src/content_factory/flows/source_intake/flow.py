"""Manual source intake: scan source folders of uniqueization profiles."""

from __future__ import annotations

from loguru import logger
from prefect import flow

from content_factory.config.settings import get_settings, prepare_data_dirs
from content_factory.services.uniqueizer.intake import intake_sources


@flow(name="source_intake")
def source_intake() -> str:
    """Run one manual source intake pass for uniqueization profiles.

    The deployment has no schedule and runs only on demand. The pass selects
    ``shorts + uniqueization`` profiles from the registry, takes the source
    lock, checks ``ffprobe`` and imports ``sources/<language>/<uniq_slug>``.
    No other profile type or production method is scanned, and the pass never
    touches the uniq claims, cursors, stock or generator runs. A busy lock is
    a normal skip with the ``source_busy`` outcome.

    Returns:
        A short outcome code for the Prefect run.
    """
    settings = get_settings()
    prepare_data_dirs(settings)
    result = intake_sources(settings.data_dir)
    logger.bind(flow="source_intake", status=result.status).info(
        "Приём источников: {}", result.outcome
    )
    return result.outcome


__all__ = ["source_intake"]
