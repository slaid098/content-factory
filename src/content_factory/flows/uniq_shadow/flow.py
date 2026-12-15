"""Manual uniq shadow: render into an isolated root and publish nothing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger
from prefect import flow

from content_factory.config.settings import (
    GeneratorSettings,
    get_settings,
    load_generator_settings,
    prepare_data_dirs,
)
from content_factory.constants import DB_DIR
from content_factory.db.lock import (
    SOURCE_IMPORT_LOCK,
    UNIQ_SHADOW_LOCK,
    lock_path,
    try_acquire,
)
from content_factory.exceptions.generator import ProfileError
from content_factory.flows.shared.uniq import (
    ensure_output_root,
    missing_sources,
    preflight_reason,
    require_engine_profile,
)
from content_factory.schemas.generator.pipeline import (
    ArtifactKind,
    Layer,
    PipelineContext,
    PipelineResult,
)
from content_factory.schemas.profiles.registry import PipelineBlock, ProductionMethod, ProfileType
from content_factory.services import production
from content_factory.services.generator import choose_run_id, parse_names, validate_count
from content_factory.services.production import ProducerRegistry, UniqShadowProducer
from content_factory.services.profiles import list_profiles

_LAYER = Layer("uniq", "uniq", (), ArtifactKind.VIDEO)


@dataclass(frozen=True, slots=True)
class _ShadowProfile:
    """Registry profile adapted to the recipe protocol of the pipeline."""

    name: str
    language: str
    engine_profile: str

    @property
    def production(self) -> tuple[Layer, ...]:
        """Return an empty recipe; shadow is an independent step."""
        return ()


@flow(name="uniq_shadow")
def uniq_shadow(profiles: str = "", count: int = 1) -> str:
    """Render one manual shadow batch of unique copies.

    The flow never writes to the run journal, ``run.json``, stock, the text or
    assembly queues, or the legacy ``unique`` buffer. Its files stay under the
    configured shadow root. The source lock is taken after the shadow lock and
    is held for the whole render, so the source set cannot change while it is
    read; a busy source lock ends the run with ``source_busy``. An
    incompatible engine ends the manual run with an explicit reason instead of
    touching the automatic canary settings.

    Args:
        profiles: Comma-separated profile ids to render.
        count: How many copies to render for every profile.

    Returns:
        A short outcome code for the Prefect run.
    """
    settings = get_settings()
    prepare_data_dirs(settings)
    validate_count(count)
    loaded = _load_profiles(settings.data_dir, profiles)
    generator_settings = load_generator_settings()
    lock = try_acquire(lock_path(settings.data_dir / DB_DIR, UNIQ_SHADOW_LOCK))
    if lock is None:
        logger.bind(flow="uniq_shadow").info("Shadow uniq уже запущен; исход shadow_busy")
        return "shadow_busy"
    try:
        source_lock = try_acquire(lock_path(settings.data_dir / DB_DIR, SOURCE_IMPORT_LOCK))
        if source_lock is None:
            logger.bind(flow="uniq_shadow").info("Приём источников уже идёт; исход source_busy")
            return "source_busy"
        try:
            return _run_locked(settings.data_dir, generator_settings, loaded, count)
        finally:
            source_lock.release()
    finally:
        lock.release()


def _run_locked(
    data_dir: Path,
    settings: GeneratorSettings,
    loaded: tuple[_ShadowProfile, ...],
    count: int,
) -> str:
    """Render the shadow batch while the shadow lock is held."""
    reason = preflight_reason(settings, [profile.engine_profile for profile in loaded])
    if reason is not None:
        logger.bind(flow="uniq_shadow", reason=reason).warning(
            "Shadow uniq не запущен: preflight движка не пройден: {}", reason
        )
        return f"preflight:{reason}"
    missing = missing_sources(
        data_dir,
        [(profile.name, profile.language) for profile in loaded],
    )
    if missing:
        logger.bind(flow="uniq_shadow", profiles=missing).info(
            "Shadow uniq не запущен: нет доступных источников у {}; исход no_sources",
            ", ".join(missing),
        )
        return f"no_sources:{','.join(missing)}"
    return _render_batch(data_dir, settings, loaded, count)


def _render_batch(
    data_dir: Path,
    settings: GeneratorSettings,
    loaded: tuple[_ShadowProfile, ...],
    count: int,
) -> str:
    """Render into the shadow root and describe the outcome."""
    shadow_settings = settings.model_copy(
        update={
            "output_dir": settings.uniq_shadow_dir,
            "uniq_work_dir": None,
        }
    )
    ensure_output_root(shadow_settings.output_dir, subject="shadow uniq")
    now = datetime.now(UTC)
    run_id = choose_run_id(shadow_settings.output_dir, loaded, now)
    context = PipelineContext(
        profiles=loaded,
        count=count,
        data_dir=data_dir,
        settings=shadow_settings,
        run_id=run_id,
        now=now,
        journal=None,
    )
    result = production.run_pipeline(
        context,
        (_LAYER,),
        producers=ProducerRegistry({"uniq": UniqShadowProducer}),
    )
    generated, failed = _counts(result)
    status = _status(result, failed)
    logger.bind(
        flow="uniq_shadow",
        run_id=run_id,
        status=status,
        generated=generated,
        failed=failed,
        profiles=[profile.name for profile in loaded],
    ).info("Shadow uniq завершён")
    return f"run={run_id} status={status} generated={generated} failed={failed}"


def _load_profiles(data_dir: Path, value: str) -> tuple[_ShadowProfile, ...]:
    """Resolve flow names against the registry and reject broken ids."""
    names = parse_names(value)
    profiles = list_profiles(data_dir)
    resolved: list[_ShadowProfile] = []
    for name in names:
        matches = [
            profile
            for profile in profiles
            if profile.public_id == name or profile.id == name or profile.id.endswith(f"/{name}")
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
        resolved.append(
            _ShadowProfile(profile.id, profile.language, require_engine_profile(profile))
        )
    return tuple(resolved)


def _counts(result: PipelineResult) -> tuple[int, int]:
    """Count published and failed shadow items across every layer."""
    produced = [artifact for outcome in result.layers for artifact in outcome.produced]
    generated = sum(1 for artifact in produced if artifact.meta.get("status") == "downloaded")
    failed = len(result.failures) + sum(
        1 for artifact in produced if artifact.meta.get("status") == "failed"
    )
    return generated, failed


def _status(result: PipelineResult, failed: int) -> str:
    """Return the shadow outcome code without writing a report."""
    if failed:
        return "failed"
    if any(
        artifact.meta.get("status") == "retry"
        for outcome in result.layers
        for artifact in outcome.produced
    ):
        return "retry"
    return "done"


__all__ = ["uniq_shadow"]
