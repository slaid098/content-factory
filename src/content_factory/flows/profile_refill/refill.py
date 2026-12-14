"""Orchestration of one profile refill tick.

The flow entry only opens the connection and delegates here. This module
loads the step settings, calls the generation half, then the independent uniq
half, and combines their outcomes.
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
from content_factory.flows.profile_refill.uniq import run_uniq, uniq_candidates
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileInfo,
)
from content_factory.schemas.steps.settings import StepName, StepSettings, TickOutcome
from content_factory.services.profiles import decide_refill
from content_factory.services.stock import sync_stock


def _tick_inputs(
    connection: Connection,
    profiles: tuple[ProfileInfo, ...],
    config: GeneratorConfig,
) -> tuple[
    dict[str, StepSettings],
    dict[str, StepSettings],
    tuple[ProfileInfo, ...],
    tuple[StepSettings, ...],
    tuple[StepSettings, ...],
]:
    """Load the settings and select the generation and uniq participants."""
    step_settings = list_settings(
        connection,
        (profile.id for profile in profiles),
        StepName.GENERATION,
        config,
    )
    uniq_settings = list_settings(
        connection,
        (profile.id for profile in profiles),
        StepName.UNIQ,
        config,
    )
    generation = tuple(
        profile
        for profile in profiles
        if profile.method in (ProductionMethod.GENERATION, ProductionMethod.PROGRAMMATIC)
        and PipelineBlock.GENERATION in profile.pipeline
    )
    return (
        step_settings,
        uniq_settings,
        generation,
        participants(generation, step_settings),
        uniq_candidates(profiles, uniq_settings),
    )


def run_tick(
    connection: Connection,
    settings: Settings,
    profiles: Iterable[ProfileInfo],
    config: GeneratorConfig,
    starter: Callable[[str, int, ContentType], None] | None,
    uniq_starter: Callable[[str, int], None] | None,
) -> str:
    """Run one refill tick and return the combined outcome code."""
    profiles = tuple(profiles)
    step_settings, uniq_settings, generation, gen_participants, canaries = _tick_inputs(
        connection, profiles, config
    )
    now = datetime.now(UTC)
    if not gen_participants and not canaries:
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
    gen_code = _generation_code(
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
    uniq_code = run_uniq(
        connection,
        settings.data_dir,
        profiles,
        uniq_settings,
        before,
        after,
        uniq_starter,
        now,
    )
    return combine(gen_code, uniq_code, bool(gen_participants))


def combine(gen_code: str, uniq_code: str | None, gen_participants: bool) -> str:
    """Join the independent generation and uniq outcomes for the tick."""
    if uniq_code is None:
        return gen_code
    if not gen_participants:
        return uniq_code
    return f"{gen_code}|{uniq_code}"


__all__ = ["run_tick"]
