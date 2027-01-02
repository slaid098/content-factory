"""One generation manager tick: teardown, supplier top-up and one rental."""

from __future__ import annotations

from datetime import UTC, datetime

from loguru import logger
from prefect import flow

from content_factory.config.settings import (
    get_settings,
    load_generator_settings,
    prepare_data_dirs,
)
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import ConfigError
from content_factory.services.generation.manager import run_manager
from content_factory.services.generator.vast_cli import VastProvider

_FLOW = "generation_manager"


@flow(name=_FLOW)
def generation_manager(
    *,
    provider: VastProvider | None = None,
    now: datetime | None = None,
) -> str:
    """Run one manager tick and return its counters.

    The flow opens the database first and leaves without a Vast.ai call when the
    manager finds neither ``to_kill`` servers nor queued work nor an active
    supplier below its threshold. ``prefect.yaml`` runs this deployment every
    two minutes with ``concurrency_limit: 1``.

    Args:
        provider: Vast.ai client; tests inject a fake one and production uses the
            CLI client built by the manager only when it spends or destroys.
        now: Tick moment; current aware UTC time by default.
    """
    settings = get_settings()
    prepare_data_dirs(settings)
    generator = load_generator_settings()
    moment = now or datetime.now(UTC)
    db_path = settings.data_dir / DB_DIR / DB_FILENAME
    try:
        connection = connect(db_path)
    except (OSError, ConfigError, DatabaseError) as ex:
        logger.bind(flow=_FLOW, error=ex, error_type=type(ex).__name__).error(
            "База генерации недоступна"
        )
        raise
    try:
        report = run_manager(
            connection,
            data_dir=settings.data_dir,
            generator=generator,
            now=moment,
            provider=provider,
        )
    finally:
        connection.close()
    return report.code()


__all__ = ["generation_manager"]
