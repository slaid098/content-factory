"""Automatic uniq canary: render profile sources into their own run namespace."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger
from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import (
    GeneratorSettings,
    get_settings,
    load_generator_settings,
    prepare_data_dirs,
)
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db import generator_runs
from content_factory.db.connection import connect
from content_factory.db.lock import UNIQ_LOCK, lock_path, try_acquire
from content_factory.db.run_journal import RunJournalWriter
from content_factory.db.sources import count_available_sources
from content_factory.db.steps import list_settings
from content_factory.exceptions.errors import ProfileStorageError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.database.port import Connection
from content_factory.schemas.generator.pipeline import (
    ArtifactKind,
    Layer,
    PipelineContext,
    PipelineResult,
)
from content_factory.schemas.generator.run import RunReport, RunStatus
from content_factory.schemas.steps.settings import StepMode, StepName
from content_factory.services import production
from content_factory.services.generator import (
    parse_names,
    profile_slug,
    validate_count,
    write_report,
)
from content_factory.services.production.uniq_engine import is_incompatibility, preflight
from content_factory.services.profiles import list_profiles
from content_factory.services.steps import pause_step
from content_factory.utils.run_id import profile_run_dir

if TYPE_CHECKING:
    from collections.abc import Sequence

    from content_factory.schemas.generator.pipeline import Artifact
    from content_factory.schemas.profiles.registry import ProfileInfo

_LAYER = Layer("uniq", "uniq", (), ArtifactKind.VIDEO)
_CONTENT_TYPE = "video"


@dataclass(frozen=True, slots=True)
class _UniqProfile:
    """Registry profile adapted to the recipe protocol of the pipeline."""

    name: str
    language: str

    @property
    def production(self) -> tuple[Layer, ...]:
        """Return an empty recipe; uniq is an independent step, not a layer."""
        return ()


@flow(name="uniq_batch")
def uniq_batch(profiles: str = "", count: int = 1) -> str:
    """Render one automatic uniq batch for the requested profiles.

    The flow is started only by ``profile_refill`` and has no schedule of its
    own. It uses the separate uniq output root and lock, so a concurrent
    generation batch neither shares its run ids nor its ``rotation.json``.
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
    loaded = _load_profiles(settings.data_dir, profiles)
    generator_settings = load_generator_settings()
    lock = try_acquire(lock_path(settings.data_dir / DB_DIR, UNIQ_LOCK))
    if lock is None:
        logger.bind(flow="uniq_batch").info("Uniq уже запущен; исход uniq_busy")
        return "uniq_busy"
    try:
        return _run_locked(settings.data_dir, generator_settings, loaded, count)
    finally:
        lock.release()


def _run_locked(
    data_dir: Path,
    settings: GeneratorSettings,
    loaded: Sequence[_UniqProfile],
    count: int,
) -> str:
    """Run one uniq batch while the uniq lock is held."""
    runtime = load_runtime_config(data_dir / CONFIG_DIR / CONFIG_FILENAME)
    now = datetime.now(UTC)
    loaded = _auto_only(data_dir, loaded, runtime.generator)
    if not loaded:
        logger.bind(flow="uniq_batch").info(
            "Uniq не запущен: ни у одного профиля шаг не в auto; исход not_auto"
        )
        return "not_auto"
    reason = _preflight(settings, loaded)
    if reason is not None:
        _pause_all(data_dir, loaded, reason, runtime.generator, now)
        logger.bind(flow="uniq_batch", reason=reason).warning(
            "Uniq не запущен: preflight движка не пройден: {}", reason
        )
        return f"preflight:{reason}"
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        available = {
            profile.name: count_available_sources(connection, profile.language, profile.name)
            for profile in loaded
        }
    finally:
        connection.close()
    missing = [profile.name for profile in loaded if available[profile.name] == 0]
    if missing:
        logger.bind(flow="uniq_batch", profiles=missing).info(
            "Uniq не запущен: нет доступных источников у {}; исход no_sources",
            ", ".join(missing),
        )
        return f"no_sources:{','.join(missing)}"
    run_settings = settings.model_copy(update={"output_dir": settings.uniq_output_dir})
    run_dir_root = run_settings.output_dir
    _ensure_root(run_dir_root)
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        run_id = _choose_run_id(run_dir_root, loaded, now, connection)
    finally:
        connection.close()
    journal = RunJournalWriter(data_dir / DB_DIR / DB_FILENAME)
    journal.start_run(
        run_id=run_id,
        profiles=[profile.name for profile in loaded],
        count=count,
        content_type=_CONTENT_TYPE,
    )
    context = PipelineContext(
        profiles=tuple(loaded),
        count=count,
        data_dir=data_dir,
        settings=run_settings,
        run_id=run_id,
        now=now,
        journal=journal,
    )
    try:
        result = production.run_pipeline(
            context,
            (_LAYER,),
            producers=production.default_producers(),
        )
    except BaseException as ex:
        journal.finish_run(run_id, RunStatus.FAILED.value, str(ex))
        raise
    reports = [production.build_report(profile, (_LAYER,), context, result) for profile in loaded]
    for profile, report in zip(loaded, reports, strict=True):
        run_dir = profile_run_dir(
            run_dir_root,
            profile.language,
            profile_slug(profile),
            run_id,
        )
        write_report(run_dir, report)
    status = _batch_status(reports)
    journal.finish_run(run_id, status)
    incompatibility = _incompatibility(result)
    if incompatibility is not None:
        _pause_all(data_dir, loaded, incompatibility, runtime.generator, now)
    generated = sum(report.totals.generated for report in reports)
    failed = sum(report.totals.failed for report in reports)
    logger.bind(
        flow="uniq_batch",
        run_id=run_id,
        status=status,
        generated=generated,
        failed=failed,
        profiles=[profile.name for profile in loaded],
    ).info("Партия uniq завершена")
    if incompatibility is not None:
        return f"paused:{incompatibility}"
    return f"run={run_id} status={status} generated={generated} failed={failed}"


def _auto_only(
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


def _load_profiles(data_dir: Path, value: str) -> tuple[_UniqProfile, ...]:
    """Resolve flow names against the registry and reject broken ids."""
    names = parse_names(value)
    profiles = list_profiles(data_dir)
    resolved: list[_UniqProfile] = []
    for name in names:
        info = _resolve_profile(profiles, name)
        resolved.append(_UniqProfile(info.id, info.language))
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
    return matches[0]


def _preflight(settings: GeneratorSettings, profiles: Sequence[_UniqProfile]) -> str | None:
    """Return the reason of an incompatible engine, or ``None``."""
    result = preflight(
        settings.uniq_executable,
        profiles=[profile.name for profile in profiles],
        timeout=min(settings.uniq_timeout, 30),
        cwd=settings.uniq_cwd,
    )
    return None if result.ok else result.reason


def _pause_all(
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


def _choose_run_id(
    root: Path,
    profiles: Sequence[_UniqProfile],
    now: datetime,
    connection: Connection,
) -> str:
    """Return a uniq run id outside the suffix range of generation ids.

    The journal is shared with generation, so a same-second run must not pick
    the same id before the other flow has inserted its row. Generation tries
    suffixes ``-1`` … ``-99``; the uniq namespace starts at ``-1000`` and
    therefore cannot collide with it even in a race.
    """
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    for suffix in range(1000, 1100):
        candidate = f"{stamp}-{suffix}"
        if any(
            (root / profile.language / profile_slug(profile) / candidate).exists()
            for profile in profiles
        ):
            continue
        if generator_runs.get_run(connection, candidate) is None:
            return candidate
    raise ProfileError("не удалось подобрать свободный run_id uniq")


def _ensure_root(root: Path) -> None:
    """Create the uniq output root before the first profile directory."""
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as ex:
        raise ProfileError(f"не удалось создать каталог uniq {root}: {ex}") from ex


def _batch_status(reports: Sequence[RunReport]) -> str:
    """Collapse profile reports into one run status."""
    if any(report.status is RunStatus.FAILED for report in reports):
        return RunStatus.FAILED.value
    if any(report.status is RunStatus.RETRY for report in reports):
        return RunStatus.RETRY.value
    return RunStatus.DONE.value


def _incompatibility(result: PipelineResult) -> str | None:
    """Return a permanent engine reason that must pause the canary."""
    for failure in result.failures:
        if is_incompatibility(failure.reason):
            return failure.reason
    for outcome in result.layers:
        for artifact in outcome.produced:
            if _failed_artifact(artifact) and is_incompatibility(str(artifact.meta.get("error"))):
                return str(artifact.meta.get("error"))
    return None


def _failed_artifact(artifact: Artifact) -> bool:
    """Return whether an artifact names a permanent producer failure."""
    return artifact.meta.get("status") == "failed"


__all__ = ["uniq_batch"]
