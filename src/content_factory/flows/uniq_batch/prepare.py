"""Profile selection and preparation of one automatic uniq batch.

The flow entry loads the request; this module resolves the registry names,
keeps only profiles whose uniq step is in ``auto``, checks the engine and the
source queue, and chooses a run id outside the generation namespace.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import generator_runs
from content_factory.db.connection import connect
from content_factory.db.steps import list_settings
from content_factory.exceptions.errors import ProfileStorageError
from content_factory.exceptions.generator import ProfileError
from content_factory.flows.shared.uniq import require_engine_profile
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.generator.pipeline import Layer
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileType,
)
from content_factory.schemas.steps.settings import StepMode, StepName
from content_factory.services.generator import parse_names, profile_slug
from content_factory.services.profiles import list_profiles
from content_factory.services.steps import pause_step

if TYPE_CHECKING:
    from collections.abc import Sequence

    from content_factory.schemas.profiles.registry import ProfileInfo


@dataclass(frozen=True, slots=True)
class _UniqProfile:
    """Registry profile adapted to the recipe protocol of the pipeline."""

    name: str
    language: str
    engine_profile: str

    @property
    def production(self) -> tuple[Layer, ...]:
        """Return an empty recipe; uniq is an independent step, not a layer."""
        return ()


def load_profiles(data_dir: Path, value: str) -> tuple[_UniqProfile, ...]:
    """Resolve flow names against the registry and reject broken ids."""
    names = parse_names(value)
    profiles = list_profiles(data_dir)
    resolved: list[_UniqProfile] = []
    for name in names:
        info = _resolve_profile(profiles, name)
        resolved.append(_UniqProfile(info.id, info.language, require_engine_profile(info)))
    return tuple(resolved)


def _resolve_profile(profiles: Sequence[ProfileInfo], name: str) -> ProfileInfo:
    """Return the registry profile named by a full or short id."""
    matches = [
        profile for profile in profiles if profile.id == name or profile.id.endswith(f"/{name}")
    ]
    if not matches:
        raise ProfileError(f"профиль не найден: {name}")
    if len(matches) > 1:
        raise ProfileError(f"имя профиля неоднозначно, укажите категорию: {name}")
    profile = matches[0]
    if (
        profile.profile_type is not ProfileType.SHORTS
        or profile.method is not ProductionMethod.UNIQUEIZATION
        or PipelineBlock.UNIQ not in profile.pipeline
    ):
        raise ProfileError(
            f"профиль {profile.id} не участвует в уникализации: "
            f"{profile.profile_type.value}/{profile.method.value}"
        )
    return profile


def auto_only(
    data_dir: Path,
    profiles: Sequence[_UniqProfile],
    config: GeneratorConfig,
) -> tuple[_UniqProfile, ...]:
    """Keep only profiles whose uniq step is in ``auto``.

    A manual flow run may name any profile; the automatic canary still never
    renders a profile the user has not switched to ``auto``. Profiles left out
    are named in the log, so a no-op run has an explicit reason.
    """
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        settings = list_settings(
            connection,
            (profile.name for profile in profiles),
            StepName.UNIQ,
            config,
        )
    finally:
        connection.close()
    auto = tuple(profile for profile in profiles if settings[profile.name].mode is StepMode.AUTO)
    skipped = [profile.name for profile in profiles if profile not in auto]
    if skipped:
        logger.bind(flow="uniq_batch", profiles=skipped).info(
            "Uniq пропускает профили не в auto: {}", ", ".join(skipped)
        )
    return auto


def pause_all(
    data_dir: Path,
    profiles: Sequence[_UniqProfile],
    reason: str,
    config: GeneratorConfig,
    now: datetime,
) -> None:
    """Pause the uniq step of every profile of the failed preflight best effort."""
    for profile in profiles:
        try:
            pause_step(
                data_dir,
                profile.name,
                StepName.UNIQ,
                reason,
                config=config,
                now=now,
            )
        except (ProfileError, ProfileStorageError) as ex:
            logger.bind(
                profile_id=profile.name,
                error=ex,
                error_type=type(ex).__name__,
            ).warning("Не удалось поставить uniq профиля {} на паузу", profile.name)


def choose_run_id(
    root: Path,
    data_dir: Path,
    profiles: Sequence[_UniqProfile],
    now: datetime,
) -> str:
    """Return a uniq run id outside the suffix range of generation ids.

    The journal is shared with generation, so a same-second run must not pick
    the same id before the other flow has inserted its row. Generation tries
    suffixes ``-1`` … ``-99``; the uniq namespace starts at ``-1000`` and
    therefore cannot collide with it even in a race.
    """
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        for suffix in range(1000, 1100):
            candidate = f"{stamp}-{suffix}"
            if any(
                (root / profile.language / profile_slug(profile) / candidate).exists()
                for profile in profiles
            ):
                continue
            if generator_runs.get_run(connection, candidate) is None:
                return candidate
    finally:
        connection.close()
    raise ProfileError("не удалось подобрать свободный run_id uniq")


__all__ = ["auto_only", "choose_run_id", "load_profiles", "pause_all"]
