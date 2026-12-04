"""Daily retention of stored browser incidents."""

from __future__ import annotations

import asyncio

from loguru import logger
from prefect import flow

from content_factory.services.incidents import prune_incidents

DEPLOYMENT_NAME = "content-factory-incidents-prune"


@flow(name=DEPLOYMENT_NAME)
async def content_factory_incidents_prune() -> int:
    """Delete expired incidents and the oldest above the storage limit.

    The filesystem pass runs in a worker thread so the Prefect event loop is
    not blocked by directory scanning.

    Returns:
        Number of deleted incident directories.
    """
    deleted = await asyncio.to_thread(prune_incidents)
    logger.bind(flow=DEPLOYMENT_NAME, deleted=deleted).info(
        "Уборка инцидентов удалила {} каталогов", deleted
    )
    return deleted


__all__ = ["DEPLOYMENT_NAME", "content_factory_incidents_prune"]
