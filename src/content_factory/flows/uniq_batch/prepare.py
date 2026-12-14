"""Profile selection and preparation of one uniq batch.

The flow entry loads the request; this module resolves the registry names of a
manual run, chooses the single scheduled candidate, keeps the identity of the
uniq step exact and counts the deficit of its target. The scheduled candidate
is the first ``shorts + uniqueization`` profile with a ``uniq`` block and an
``auto`` step with a positive target; a missing settings row is ``manual`` with
a zero target and never takes part.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import generator_runs, uniq
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.steps import list_settings
from content_factory.db.stock import count_ready
from content_factory.exceptions.errors import ProfileStorageError
from content_factory.exceptions.generator import ProfileError
from content_factory.flows.shared.uniq import require_engine_profile
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.generator.pipeline import Layer
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileInfo,
    ProfileType,
)
from content_factory.schemas.steps.settings import StepMode, StepName, StepSettings, TickOutcome
from content_factory.services.generator import parse_names, profile_slug
from content_factory.services.profiles import list_profiles, title_policy
from content_factory.services.steps import pause_step, record_tick

if TYPE_CHECKING:
    from collections.abc import Sequence

    from content_factory.schemas.database.port import Connection

_CONTENT_TYPE = ContentType.VIDEO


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


@dataclass(frozen=True, slots=True)
class ScheduledUniq:
    """Candidate of the automatic tick and its remaining target.

    ``count`` is zero when the ready stock and the active copies already cover
    the target and no claim waits for a retry; the tick then has nothing to
    start. A positive ``count`` may also be a resume pass over claims that
    fill the target, never a plan to add a copy beyond it. ``stock``,
    ``active_claims`` and ``in_flight`` are kept for the log of the decision.
    """

    profile: _UniqProfile
    settings: StepSettings
    stock: int
    active_claims: int
    in_flight: int
    count: int


def is_uniq_profile(profile: ProfileInfo) -> bool:
    """Return whether a registry profile belongs to the uniq lane.

    The identity is exact: only a shorts uniqueization profile with the
    ``uniq`` block of its pipeline may render copies. A generation profile
    with a leftover uniq settings row is never selected.
    """
    return (
        profile.profile_type is ProfileType.SHORTS
        and profile.method is ProductionMethod.UNIQUEIZATION
        and PipelineBlock.UNIQ in profile.pipeline
    )


def load_profiles(data_dir: Path, value: str) -> tuple[_UniqProfile, ...]:
    """Resolve flow names against the registry and reject broken ids."""
    names = parse_names(value)
    profiles = list_profiles(data_dir)
    resolved: list[_UniqProfile] = []
    for name in names:
        resolved.append(_adapt(_resolve_profile(profiles, name)))
    return tuple(resolved)


def scheduled_uniq(
    data_dir: Path,
    config: GeneratorConfig,
    now: datetime,
) -> ScheduledUniq | None:
    """Return the scheduled candidate of one tick and its deficit.

    Only a profile whose identity matches the uniq lane, whose ``uniq`` step
    is ``auto`` and whose target is positive takes part. The first profile in
    id order wins; several candidates are logged as a warning. No candidate is
    not an error: the tick has nothing to start.

    The deficit is ``max(0, target - stock - active_claims - in_flight)``. Only
    ready stock counts, and a claim and its journal item are counted once.
    When active claims already cover the target, a pass over resumable claims
    replaces the empty deficit, so a retry is not stranded until a manual run;
    that pass takes over existing claims and never creates a new copy.
    ``refill_at`` of the uniq step is stored for compatibility and never takes
    part in the decision.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        config: Global generator goal and threshold for missing rows.
        now: Current aware UTC time used for the claim leases.

    Returns:
        The candidate with its numbers, or ``None`` when no profile takes part.
    """
    profiles = tuple(profile for profile in list_profiles(data_dir) if is_uniq_profile(profile))
    if not profiles:
        return None
    db_path = data_dir / DB_DIR / DB_FILENAME
    connection = connect(db_path)
    try:
        settings = list_settings(
            connection,
            (profile.id for profile in profiles),
            StepName.UNIQ,
            config,
        )
        candidates = tuple(
            profile
            for profile in profiles
            if settings[profile.id].mode is StepMode.AUTO and settings[profile.id].target > 0
        )
        if not candidates:
            return None
        if len(candidates) > 1:
            logger.bind(profiles=[profile.id for profile in candidates]).warning(
                "Uniq: в режиме auto больше одного профиля; участвует первый"
            )
        chosen = candidates[0]
        current = settings[chosen.id]
        stock = _ready_stock(connection, db_path, chosen)
        active_claims = uniq.count_active_claims(connection, chosen.id, now)
        in_flight = generator_runs.count_in_flight_items(connection, chosen.id)
        count = max(0, current.target - stock - active_claims - in_flight)
        if count == 0 and stock < current.target:
            count = _resume_deficit(connection, current, chosen.id, stock, in_flight, now)
    finally:
        connection.close()
    return ScheduledUniq(
        profile=_adapt(chosen),
        settings=current,
        stock=stock,
        active_claims=active_claims,
        in_flight=in_flight,
        count=count,
    )


def _resume_deficit(
    connection: Connection,
    settings: StepSettings,
    profile_id: str,
    stock: int,
    in_flight: int,
    now: datetime,
) -> int:
    """Plan a pass over retryable claims when active claims cover the target.

    The deficit subtracts active claims to avoid planning duplicate copies, so
    a retry claim that fills the target would otherwise wait forever: no run
    would ever take it over. Such a pass resumes existing claims instead of
    creating new copies, so the target stays a hard limit. In-flight items
    already own their slots and are not doubled by the pass.
    """
    capacity = max(0, settings.target - stock - in_flight)
    if capacity == 0:
        return 0
    return min(uniq.count_resumable_claims(connection, profile_id, now), capacity)


def _ready_stock(connection: Connection, db_path: Path, profile: ProfileInfo) -> int:
    """Return the ready stock of one uniq profile by its delivery policy."""
    return count_ready(
        connection,
        db_path,
        profile.id,
        needs_title=title_policy(profile.delivery.title).needs_generation,
        content_type=_CONTENT_TYPE,
    )


def _adapt(profile: ProfileInfo) -> _UniqProfile:
    """Adapt a registry profile to the recipe protocol of the pipeline."""
    return _UniqProfile(profile.id, profile.language, require_engine_profile(profile))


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
    if not is_uniq_profile(profile):
        raise ProfileError(
            f"профиль {profile.id} не участвует в уникализации: "
            f"{profile.profile_type.value}/{profile.method.value}"
        )
    return profile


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


def record_scheduled(
    data_dir: Path,
    settings: StepSettings,
    outcome: TickOutcome,
    now: datetime,
    *,
    error: str | None = None,
) -> None:
    """Record the guard outcome of one scheduled uniq tick, best effort.

    A database failure of the counter update must not abort the tick that
    already rendered its copies; the flow keeps the outcome code in its log.
    """
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        logger.bind(
            profile_id=settings.profile_id,
            step=settings.step.value,
            error=ex,
            error_type=type(ex).__name__,
        ).error("Не удалось записать исход тика uniq профиля {}", settings.profile_id)
        return
    try:
        record_tick(connection, settings, outcome, now=now, error=error)
    finally:
        connection.close()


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


__all__ = [
    "ScheduledUniq",
    "choose_run_id",
    "is_uniq_profile",
    "load_profiles",
    "pause_all",
    "record_scheduled",
    "scheduled_uniq",
]
