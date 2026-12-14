"""Dating batch pipeline: plan, rent, generate, post-process and report."""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from content_factory.config.settings import (
    GeneratorSettings,
    get_settings,
    load_generator_settings,
)
from content_factory.constants import PROFILES_DIR
from content_factory.db import generator_runs
from content_factory.db.steps import get_settings as get_step_settings
from content_factory.exceptions.generator import GeneratorError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.database.port import Connection
from content_factory.schemas.generator.journal import (
    LANE_PRODUCERS,
    RUN_KIND_GENERATION,
    RUN_KIND_UNIQ,
    RunJournal,
)
from content_factory.schemas.generator.queue import TickReport
from content_factory.schemas.generator.run import RunStatus
from content_factory.schemas.profiles.registry import PipelineBlock, ProductionMethod
from content_factory.schemas.steps.settings import StepName, is_applicable
from content_factory.services.generator import media, profiles, rotation, safety
from content_factory.services.generator import queue as generator_queue
from content_factory.services.generator.batch import _run_all
from content_factory.services.generator.comfy import (
    _ClientFactory,
    _SessionFactory,
    _Store,
)
from content_factory.services.generator.plan import (
    _PlannedItem,
    plan_batch,
    planned_item,
    validate_count,
)
from content_factory.services.generator.profiles import (
    _Profile,
    choose_run_id,
    load_profile,
    parse_names,
    vast_layer,
)
from content_factory.services.generator.queue import ItemHandler
from content_factory.services.generator.report import _status
from content_factory.services.generator.resume import resume_unfinished
from content_factory.services.generator.rotation import read_profile_cursor
from content_factory.services.generator.script import ScriptProducer
from content_factory.utils.run_id import validate_run_id

PlannedItem = _PlannedItem


@dataclass(frozen=True, slots=True)
class _BatchResult:
    """Outcome of one ``generate_batch`` call."""

    run_id: str
    status: str
    run_dirs: tuple[Path, ...]
    generated: int
    failed: int
    dry_run: bool


def generate_batch(
    profiles: str = "dating/profile_2",
    count: int = 1,
    dry_run: bool = False,
    *,
    run_id: str | None = None,
    data_dir: Path | None = None,
    settings: GeneratorSettings | None = None,
    session_factory: _SessionFactory | None = None,
    client_factory: _ClientFactory | None = None,
    store: _Store | None = None,
    safety_checker: safety._Checker | None = None,
    rng: random.Random | None = None,
    now: datetime | None = None,
    journal: RunJournal | None = None,
    plan: Sequence[_PlannedItem] | None = None,
) -> _BatchResult:
    """Produce a batch of dating videos and write ``run.json``.

    Every profile and plan is validated before the first rent. The server is
    destroyed as soon as generation ends and the teardown is verified against
    the Vast.ai instance list. A downloaded source is the result of this call:
    text and assembly run later in their own queue ticks. With safety enabled,
    one Clef request on a synthetic frame runs before the rent; every
    downloaded source is then checked.

    Args:
        profiles: Comma-separated profile names, for example
            ``"dating/profile_2,dating/profile_1"``.
        count: Videos per profile, at least one.
        dry_run: Build plans and write ``run.json`` without any network call.
        run_id: Run id chosen by the calling pipeline; picked locally when
            omitted.
        data_dir: Runtime data directory; defaults to the process settings.
        settings: Generator settings; defaults to the environment.
        session_factory: Rental factory; tests inject a fake server.
        client_factory: ComfyUI client factory; tests inject a fake client.
        store: Saver of downloaded bytes; tests avoid calling ffmpeg.
        safety_checker: Clef frame checker; tests inject a fake one.
        rng: Random source, seeded in tests.
        now: Run start moment, fixed in tests.
        journal: Run journal; the calling flow passes its writer.
        plan: Plan restored from the journal; never rebuilt when present.

    Returns:
        Run id, final status, output directories and counters.

    Raises:
        GeneratorError: ``count`` is not positive or the Clef preflight fails
            before rent.
        SafetyError: Clef cannot check the synthetic preflight frame.
        ProfileError: A profile is missing or malformed, or a batch asks for
            repeats while the profile has only one card.
    """
    config = settings or load_generator_settings()
    if not config.safety_enabled:
        logger.bind(stage="safety").warning(
            "Проверка кадров Clef выключена: GENERATOR_SAFETY_ENABLED=false"
        )
    root = (data_dir or get_settings().data_dir) / PROFILES_DIR
    names = parse_names(profiles)
    validate_count(count)
    randomizer = rng or random.Random()  # noqa: S311 — variety, not secrets
    loaded = [load_profile(name, root) for name in names]
    started = now or datetime.now(UTC)
    selected_run_id = validate_run_id(
        run_id if run_id is not None else choose_run_id(config.output_dir, loaded, started)
    )
    layers = [vast_layer(profile) for profile in loaded]
    prepared = _prepare(config, loaded, count, selected_run_id, randomizer, plan)
    checker = _prepare_media(config, dry_run, safety_checker)
    data_root = root.parent
    run_dirs, generated, failed, retry = _run_all(
        prepared,
        layers,
        config,
        selected_run_id,
        started,
        count,
        dry_run,
        session_factory,
        client_factory,
        store,
        checker,
        randomizer,
        data_root,
        journal,
    )
    return _batch_result(selected_run_id, dry_run, run_dirs, generated, failed, retry)


def _batch_result(
    run_id: str,
    dry_run: bool,
    run_dirs: Sequence[Path],
    generated: int,
    failed: int,
    retry: int = 0,
) -> _BatchResult:
    """Build the outcome of one batch from its counters."""
    status = RunStatus.DRY_RUN if dry_run else _status(generated, failed, retry)
    return _BatchResult(
        run_id=run_id,
        status=status.value,
        run_dirs=tuple(run_dirs),
        generated=generated,
        failed=failed,
        dry_run=dry_run,
    )


def _prepare_media(
    config: GeneratorSettings,
    dry_run: bool,
    injected: safety._Checker | None,
) -> safety._Checker | None:
    """Check free space and run the Clef preflight before the first rent."""
    if dry_run:
        return None
    media.ensure_free_space(config.output_dir)
    if not config.safety_enabled:
        return None
    checker = injected or safety.FrameChecker(config)
    checker.preflight()
    return checker


def _prepare(
    config: GeneratorSettings,
    loaded: list[_Profile],
    count: int,
    run_id: str,
    randomizer: random.Random,
    plan: Sequence[_PlannedItem] | None = None,
) -> list[tuple[_Profile, tuple[_PlannedItem, ...]]]:
    """Read the rotation cursor of every profile and build its batch plan.

    An explicit *plan* comes from the run journal and is never rebuilt: the
    producers keep the cards, seeds and lengths written before the first
    network call.
    """
    if plan is not None:
        return _prepare_from_plan(loaded, count, plan)
    return [
        (
            profile,
            plan_batch(
                profile,
                count,
                run_id,
                rng=randomizer,
                start_after=rotation.read_cursor(
                    rotation.cursor_path(
                        config.output_dir,
                        profile.language,
                        profiles.profile_slug(profile),
                    )
                ),
            ),
        )
        for profile in loaded
    ]


def _prepare_from_plan(
    loaded: list[_Profile],
    count: int,
    plan: Sequence[_PlannedItem],
) -> list[tuple[_Profile, tuple[_PlannedItem, ...]]]:
    """Group journal items by profile and require exactly *count* per profile."""
    prepared: list[tuple[_Profile, tuple[_PlannedItem, ...]]] = []
    for profile in loaded:
        items = tuple(item for item in plan if item.profile == profile.name)
        if len(items) != count:
            raise GeneratorError(
                f"журнал рана дал {len(items)} элементов профиля {profile.name!r}, "
                f"ожидалось {count}"
            )
        prepared.append((profile, items))
    unknown = {item.profile for item in plan} - {profile.name for profile in loaded}
    if unknown:
        raise GeneratorError(f"журнал рана содержит чужие профили: {sorted(unknown)}")
    return prepared


@dataclass(frozen=True, slots=True)
class _QueueSpec:
    """Statuses and database transitions of one lane and local step."""

    run_kind: str
    producers: tuple[str, ...]
    step: StepName
    queued: tuple[str, ...]
    claim: Callable[..., bool]
    mark: Callable[..., bool]
    release: Callable[..., bool]


_QUEUES = {
    (RUN_KIND_GENERATION, StepName.TEXT): _QueueSpec(
        run_kind=RUN_KIND_GENERATION,
        producers=LANE_PRODUCERS[RUN_KIND_GENERATION],
        step=StepName.TEXT,
        queued=(generator_runs.DOWNLOADED,),
        claim=generator_runs.claim_text,
        mark=generator_runs.mark_text_ready,
        release=generator_runs.release_text,
    ),
    (RUN_KIND_GENERATION, StepName.ASSEMBLY): _QueueSpec(
        run_kind=RUN_KIND_GENERATION,
        producers=LANE_PRODUCERS[RUN_KIND_GENERATION],
        step=StepName.ASSEMBLY,
        queued=(generator_runs.DOWNLOADED, generator_runs.TEXT_READY),
        claim=generator_runs.claim_assembly,
        mark=generator_runs.mark_assembled,
        release=generator_runs.release_assembly,
    ),
    (RUN_KIND_UNIQ, StepName.TEXT): _QueueSpec(
        run_kind=RUN_KIND_UNIQ,
        producers=LANE_PRODUCERS[RUN_KIND_UNIQ],
        step=StepName.TEXT,
        queued=(generator_runs.DOWNLOADED,),
        claim=generator_runs.claim_text,
        mark=generator_runs.mark_text_ready,
        release=generator_runs.release_text,
    ),
    (RUN_KIND_UNIQ, StepName.ASSEMBLY): _QueueSpec(
        run_kind=RUN_KIND_UNIQ,
        producers=LANE_PRODUCERS[RUN_KIND_UNIQ],
        step=StepName.ASSEMBLY,
        queued=(generator_runs.DOWNLOADED, generator_runs.TEXT_READY),
        claim=generator_runs.claim_assembly,
        mark=generator_runs.mark_assembled,
        release=generator_runs.release_assembly,
    ),
}


def lane(
    step: StepName,
    run_kind: str,
    producers: str | Sequence[str],
) -> tuple[str, tuple[str, ...]]:
    """Validate an explicit consumer lane of a local queue step.

    Args:
        step: ``text`` or ``assembly``.
        run_kind: ``generation`` or ``uniq``.
        producers: Comma-separated string of the deployment or a sequence.

    Returns:
        The run kind and the producer tuple of the lane.

    Raises:
        ValueError: The step is not a local queue, the run kind is unknown or
            the producers do not exactly match that lane.
    """
    selected_step = StepName(step)
    if selected_step not in (StepName.TEXT, StepName.ASSEMBLY):
        raise ValueError(f"шаг {selected_step.value!r} не является локальной очередью")
    kind = str(run_kind)
    allowed = LANE_PRODUCERS.get(kind)
    if allowed is None:
        raise ValueError(f"неизвестный run_kind очереди: {kind!r}")
    selected = _producers(producers)
    if selected != allowed:
        raise ValueError(f"продюсеры {selected!r} не принадлежат линии {kind!r}")
    return kind, selected


def tick(
    connection: Connection,
    *,
    step: StepName,
    run_kind: str,
    producers: str | Sequence[str],
    data_dir: Path,
    output_dir: Path,
    config: GeneratorConfig,
    now: datetime,
    scheduled: bool,
    handler: ItemHandler,
    uniq_output_dir: Path | None = None,
) -> TickReport:
    """Process one pass of a local queue lane and record the guard outcomes.

    Args:
        connection: Open connection to the operational database.
        step: ``text`` or ``assembly``.
        run_kind: ``generation`` or ``uniq`` lane of the consumer.
        producers: Producers of the lane; the deployment passes a string.
        data_dir: Root ``app_data`` directory with profiles.
        output_dir: Root of generated runs.
        config: Global generator goal and threshold for missing settings rows.
        now: Moment of the tick.
        scheduled: True for an automatic schedule tick, False for a manual run.
        handler: Local work of one claimed item.
        uniq_output_dir: Root of uniq runs; falls back to *output_dir*.

    Returns:
        Counters of the tick and the profiles whose guard tripped.

    Raises:
        ValueError: The step, run kind or producer set is not a known lane.
    """
    kind, selected = lane(step, run_kind, producers)
    profiles, text_profiles = _lane_profiles(
        connection,
        data_dir=data_dir,
        step=step,
        run_kind=kind,
        producers=selected,
    )
    return generator_queue.tick(
        connection,
        step=step,
        data_dir=data_dir,
        output_dir=output_dir,
        config=config,
        now=now,
        scheduled=scheduled,
        handler=handler,
        ops=_queue_ops(
            step,
            kind,
            selected,
            profiles=profiles,
            text_profiles=text_profiles,
        ),
        uniq_output_dir=uniq_output_dir,
    )


def _producers(value: str | Sequence[str]) -> tuple[str, ...]:
    """Return a deployment string or a sequence as a producer tuple."""
    parts = value.split(",") if isinstance(value, str) else value
    return tuple(dict.fromkeys(str(part).strip() for part in parts if str(part).strip()))


def _lane_profiles(
    connection: Connection,
    *,
    data_dir: Path,
    step: StepName,
    run_kind: str,
    producers: Sequence[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return applicable profiles and the subset with a ``text`` block.

    A profile that disappeared from the registry has no readable pipeline.
    Its queue rows are added to the applicable set, so the tick fails them
    with a reason instead of leaving them invisible.
    """
    from content_factory.services.profiles.registry import list_profiles

    registry = list_profiles(data_dir)
    known = {profile.id: profile for profile in registry}
    lane_profiles = {
        profile.id: profile for profile in registry if _in_lane(profile.method, run_kind)
    }
    applicable = {
        profile.id for profile in lane_profiles.values() if is_applicable(step, profile.pipeline)
    }
    queued = set(
        generator_runs.list_lane_profiles(
            connection,
            _QUEUE_STATUSES[step],
            run_kind=run_kind,
            producers=producers,
        )
    )
    unknown = queued - known.keys()
    text_profiles = {
        profile.id for profile in lane_profiles.values() if PipelineBlock.TEXT in profile.pipeline
    }
    return tuple(sorted(applicable | unknown)), tuple(sorted(text_profiles))


def _in_lane(method: ProductionMethod, run_kind: str) -> bool:
    """Return whether a profile method belongs to the run kind."""
    uniqueization = method is ProductionMethod.UNIQUEIZATION
    return uniqueization if run_kind == RUN_KIND_UNIQ else not uniqueization


_QUEUE_STATUSES = {
    StepName.TEXT: (generator_runs.DOWNLOADED,),
    StepName.ASSEMBLY: (generator_runs.DOWNLOADED, generator_runs.TEXT_READY),
}


def _queue_ops(
    step: StepName,
    run_kind: str,
    producers: Sequence[str],
    *,
    profiles: Sequence[str] = (),
    text_profiles: Sequence[str] = (),
) -> generator_queue._QueueOps:
    """Bind the database operations of one lane and local step."""
    from content_factory.services.steps.service import record_tick

    spec = _QUEUES.get((run_kind, step))
    if spec is None:
        raise ValueError(f"шаг {step.value!r} линии {run_kind!r} не является очередью")
    selected = tuple(producers)
    if selected != spec.producers:
        raise ValueError(f"продюсеры {selected!r} не принадлежат линии {run_kind!r}")
    applicable = tuple(dict.fromkeys(profiles))
    text_ready = frozenset(text_profiles)
    text_lane = tuple(profile for profile in applicable if profile in text_ready)
    plain_lane = tuple(profile for profile in applicable if profile not in text_ready)

    def claim(
        connection: Connection,
        *,
        run_id: str,
        profile: str,
        file: str,
        now: str,
    ) -> bool:
        if step is StepName.TEXT:
            return generator_runs.claim_text(
                connection,
                run_id=run_id,
                profile=profile,
                file=file,
                now=now,
                run_kind=run_kind,
                producers=selected,
                profiles=applicable,
            )
        return generator_runs.claim_assembly(
            connection,
            run_id=run_id,
            profile=profile,
            file=file,
            now=now,
            run_kind=run_kind,
            producers=selected,
            profiles=applicable,
            text_ready=profile in text_ready,
        )

    def release(
        connection: Connection,
        *,
        run_id: str,
        profile: str,
        file: str,
        error: str,
        now: str,
    ) -> bool:
        if step is StepName.TEXT:
            return generator_runs.release_text(
                connection,
                run_id=run_id,
                profile=profile,
                file=file,
                error=error,
                now=now,
            )
        return generator_runs.release_assembly(
            connection,
            run_id=run_id,
            profile=profile,
            file=file,
            error=error,
            now=now,
            text_ready=profile in text_ready,
        )

    def release_stale(
        connection: Connection,
        *,
        now: str,
        stale_before: str,
        error: str,
    ) -> int:
        return generator_runs.release_stale(
            connection,
            now=now,
            stale_before=stale_before,
            error=error,
            run_kind=run_kind,
            producers=selected,
            profiles=applicable,
            text_profiles=tuple(text_ready),
        )

    def list_profiles(connection: Connection, statuses: Sequence[str]) -> list[str]:
        if step is StepName.TEXT:
            return generator_runs.list_profiles_by_status(
                connection,
                statuses,
                run_kind=run_kind,
                producers=selected,
                profiles=applicable,
            )
        found = set(
            generator_runs.list_profiles_by_status(
                connection,
                generator_runs.TEXT_READY,
                run_kind=run_kind,
                producers=selected,
                profiles=text_lane,
            )
        )
        found.update(
            generator_runs.list_profiles_by_status(
                connection,
                (generator_runs.DOWNLOADED, generator_runs.TEXT_READY),
                run_kind=run_kind,
                producers=selected,
                profiles=plain_lane,
            )
        )
        return sorted(found)

    def list_rows(
        connection: Connection,
        statuses: Sequence[str],
        limit: int,
        *,
        profile: str | None = None,
    ) -> Sequence[generator_runs.GeneratorItemRow]:
        if step is StepName.ASSEMBLY and profile is not None:
            statuses = (
                (generator_runs.TEXT_READY,)
                if profile in text_ready
                else (generator_runs.DOWNLOADED, generator_runs.TEXT_READY)
            )
        return generator_runs.list_by_status(
            connection,
            statuses,
            limit,
            profile=profile,
            run_kind=run_kind,
            producers=selected,
            profiles=applicable,
        )

    def list_orphans(
        connection: Connection, limit: int
    ) -> Sequence[generator_runs.GeneratorItemRow]:
        return generator_runs.list_orphan_items(connection, limit=limit)

    return generator_queue._QueueOps(
        run_kind=run_kind,
        producers=selected,
        step=step,
        queued=spec.queued,
        claim=claim,
        mark=spec.mark,
        release=release,
        mark_failed=generator_runs.mark_failed,
        release_stale=release_stale,
        list_profiles=list_profiles,
        list_rows=list_rows,
        list_orphans=list_orphans,
        step_settings=get_step_settings,
        record_tick=record_tick,
    )


__all__ = [
    "PlannedItem",
    "ScriptProducer",
    "generate_batch",
    "planned_item",
    "read_profile_cursor",
    "resume_unfinished",
    "tick",
]
