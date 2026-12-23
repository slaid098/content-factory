"""Orchestration of one profile refill tick.

The flow entry only opens the connection and delegates here. This module loads
the generation settings, calls the generation half and combines its outcome.
Uniq is an independent step with its own scheduled flow, so this tick never
selects or starts it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, datetime

from loguru import logger

from content_factory.config.settings import Settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.steps import list_settings
from content_factory.flows.profile_refill.generation import (
    _generation_code,
    counts,
    participants,
    record_all,
)
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileInfo,
)
from content_factory.schemas.steps.settings import StepName, StepSettings, TickOutcome
from content_factory.services.profiles.service import decide_refill
from content_factory.services.stock import sync_stock


def _generation_inputs(
    connection: Connection,
    profiles: tuple[ProfileInfo, ...],
    config: GeneratorConfig,
) -> tuple[dict[str, StepSettings], tuple[ProfileInfo, ...], tuple[StepSettings, ...]]:
    """Load the generation settings and keep the profiles of that lane."""
    step_settings = list_settings(
        connection,
        (profile.id for profile in profiles),
        StepName.GENERATION,
        config,
    )
    generation = tuple(
        profile
        for profile in profiles
        if profile.method in (ProductionMethod.GENERATION, ProductionMethod.PROGRAMMATIC)
        and PipelineBlock.GENERATION in profile.pipeline
    )
    return step_settings, generation, participants(generation, step_settings)


def run_tick(
    connection: Connection,
    settings: Settings,
    profiles: Iterable[ProfileInfo],
    config: GeneratorConfig,
    starter: Callable[[str, int, ContentType], None] | None,
) -> str:
    """Run one generation refill tick and return its outcome code."""
    profiles = tuple(profiles)
    step_settings, generation, gen_participants = _generation_inputs(connection, profiles, config)
    now = datetime.now(UTC)
    if not gen_participants:
        record_all(
            connection,
            (step_settings[profile.id] for profile in generation),
            TickOutcome.SKIPPED,
            now,
        )
        logger.bind().info("Добор профилей выключен: нет профилей в режиме auto; исход disabled")
        return "disabled"
    db_path = settings.data_dir / DB_DIR / DB_FILENAME
    before = counts(connection, profiles, db_path)
    sync_stock(settings.data_dir)
    after = counts(connection, profiles, db_path)
    decision = decide_refill(profiles, step_settings, after)
    return _generation_code(
        connection,
        settings.data_dir,
        decision,
        step_settings,
        gen_participants,
        before,
        after,
        starter,
        now,
    )


__all__ = ["run_tick"]
