"""Automatic uniq canary: render profile sources into their own run namespace."""

from __future__ import annotations

from loguru import logger
from prefect import flow

from content_factory.config.settings import (
    get_settings,
    load_generator_settings,
    prepare_data_dirs,
)
from content_factory.constants import DB_DIR
from content_factory.db.lock import (
    SOURCE_IMPORT_LOCK,
    UNIQ_LOCK,
    lock_path,
    try_acquire,
)
from content_factory.flows.uniq_batch.batch import load_profiles, run_batch
from content_factory.services.generator import validate_count


@flow(name="uniq_batch")
def uniq_batch(profiles: str = "", count: int = 1) -> str:
    """Render one automatic uniq batch for the requested profiles.

    The flow is started only by ``profile_refill`` and has no schedule of its
    own. It uses the separate uniq output root and lock, so a concurrent
    generation batch neither shares its run ids nor its ``rotation.json``.
    The source lock is taken after the uniq lock, so the source set cannot
    change during missing-source checks, claims or rendering; a busy source
    lock ends the tick with ``source_busy`` and no claim.
    The external engine is checked before the first claim; an incompatible
    engine pauses the uniq step with a reason instead of producing a series of
    terminal item failures. An empty source queue ends the tick with an
    explicit reason and no empty run.

    Args:
        profiles: Comma-separated profile ids, usually the canary profile.
        count: How many unique copies to render for every profile.

    Returns:
        A short outcome code for the refill log and the Prefect run.
    """
    settings = get_settings()
    prepare_data_dirs(settings)
    validate_count(count)
    loaded = load_profiles(settings.data_dir, profiles)
    generator_settings = load_generator_settings()
    lock = try_acquire(lock_path(settings.data_dir / DB_DIR, UNIQ_LOCK))
    if lock is None:
        logger.bind(flow="uniq_batch").info("Uniq уже запущен; исход uniq_busy")
        return "uniq_busy"
    try:
        source_lock = try_acquire(lock_path(settings.data_dir / DB_DIR, SOURCE_IMPORT_LOCK))
        if source_lock is None:
            logger.bind(flow="uniq_batch").info("Приём источников уже идёт; исход source_busy")
            return "source_busy"
        try:
            return run_batch(settings.data_dir, generator_settings, loaded, count)
        finally:
            source_lock.release()
    finally:
        lock.release()


__all__ = ["uniq_batch"]
