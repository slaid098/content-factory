"""Explicit consumer lane of the generator text and assembly queues."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from content_factory.db import generator_runs
from content_factory.db.steps import get_settings as get_step_settings
from content_factory.schemas.database.port import Connection
from content_factory.schemas.generator.journal import (
    LANE_PRODUCERS,
    RUN_KIND_GENERATION,
    RUN_KIND_UNIQ,
)
from content_factory.schemas.profiles.registry import PipelineBlock, ProductionMethod
from content_factory.schemas.steps.settings import StepName, is_applicable
from content_factory.services.generator import queue as generator_queue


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


@dataclass(frozen=True, slots=True)
class _Lane:
    """One validated lane with the profiles applicable to its step."""

    spec: _QueueSpec
    applicable: tuple[str, ...]
    text_ready: frozenset[str]
    text_lane: tuple[str, ...]
    plain_lane: tuple[str, ...]


def prepare(
    connection: Connection,
    *,
    data_dir: Path,
    step: StepName,
    run_kind: str,
    producers: str | Sequence[str],
) -> _Lane:
    """Validate a consumer lane and collect the profiles it may touch."""
    kind, selected = _validate_lane(step, run_kind, producers)
    profiles, text_profiles = _lane_profiles(
        connection,
        data_dir=data_dir,
        step=step,
        run_kind=kind,
        producers=selected,
    )
    return _context(step, kind, selected, profiles, text_profiles)


def _validate_lane(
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


def ops(context: _Lane) -> generator_queue._QueueOps:
    """Bind the database operations of a prepared lane."""
    from content_factory.services.steps.service import record_tick

    spec = context.spec
    return generator_queue._QueueOps(
        run_kind=spec.run_kind,
        producers=spec.producers,
        step=spec.step,
        queued=spec.queued,
        claim=lambda connection, **kwargs: _claim(context, connection, **kwargs),
        mark=spec.mark,
        release=lambda connection, **kwargs: _release(context, connection, **kwargs),
        mark_failed=generator_runs.mark_failed,
        release_stale=lambda connection, **kwargs: _release_stale(context, connection, **kwargs),
        list_profiles=lambda connection, statuses: _list_profiles(context, connection, statuses),
        list_rows=lambda connection, statuses, limit, *, profile=None: _list_rows(
            context, connection, statuses, limit, profile=profile
        ),
        list_orphans=lambda connection, limit: generator_runs.list_orphan_items(
            connection, limit=limit
        ),
        step_settings=get_step_settings,
        record_tick=record_tick,
    )


def _context(
    step: StepName,
    run_kind: str,
    producers: Sequence[str],
    profiles: Sequence[str],
    text_profiles: Sequence[str],
) -> _Lane:
    """Build the lane context from a validated step and producer set."""
    spec = _QUEUES.get((run_kind, step))
    if spec is None:
        raise ValueError(f"шаг {step.value!r} линии {run_kind!r} не является очередью")
    selected = tuple(producers)
    if selected != spec.producers:
        raise ValueError(f"продюсеры {selected!r} не принадлежат линии {run_kind!r}")
    applicable = tuple(dict.fromkeys(profiles))
    text_ready = frozenset(text_profiles)
    return _Lane(
        spec=spec,
        applicable=applicable,
        text_ready=text_ready,
        text_lane=tuple(profile for profile in applicable if profile in text_ready),
        plain_lane=tuple(profile for profile in applicable if profile not in text_ready),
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
    from content_factory.services.profiles import list_profiles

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


def _claim(
    lane: _Lane,
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    now: str,
) -> bool:
    """Claim one item of the lane for its local step."""
    if lane.spec.step is StepName.TEXT:
        return generator_runs.claim_text(
            connection,
            run_id=run_id,
            profile=profile,
            file=file,
            now=now,
            run_kind=lane.spec.run_kind,
            producers=lane.spec.producers,
            profiles=lane.applicable,
        )
    return generator_runs.claim_assembly(
        connection,
        run_id=run_id,
        profile=profile,
        file=file,
        now=now,
        run_kind=lane.spec.run_kind,
        producers=lane.spec.producers,
        profiles=lane.applicable,
        text_ready=profile in lane.text_ready,
    )


def _release(
    lane: _Lane,
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    error: str,
    now: str,
) -> bool:
    """Return one item of the lane to its local queue."""
    if lane.spec.step is StepName.TEXT:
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
        text_ready=profile in lane.text_ready,
    )


def _release_stale(
    lane: _Lane,
    connection: Connection,
    *,
    now: str,
    stale_before: str,
    error: str,
) -> int:
    """Release stale claims of the lane only."""
    return generator_runs.release_stale(
        connection,
        now=now,
        stale_before=stale_before,
        error=error,
        run_kind=lane.spec.run_kind,
        producers=lane.spec.producers,
        profiles=lane.applicable,
        text_profiles=tuple(lane.text_ready),
    )


def _list_profiles(
    lane: _Lane,
    connection: Connection,
    statuses: Sequence[str],
) -> list[str]:
    """List profiles with queue rows of the lane and local step."""
    if lane.spec.step is StepName.TEXT:
        return generator_runs.list_profiles_by_status(
            connection,
            statuses,
            run_kind=lane.spec.run_kind,
            producers=lane.spec.producers,
            profiles=lane.applicable,
        )
    found = set(
        generator_runs.list_profiles_by_status(
            connection,
            generator_runs.TEXT_READY,
            run_kind=lane.spec.run_kind,
            producers=lane.spec.producers,
            profiles=lane.text_lane,
        )
    )
    found.update(
        generator_runs.list_profiles_by_status(
            connection,
            (generator_runs.DOWNLOADED, generator_runs.TEXT_READY),
            run_kind=lane.spec.run_kind,
            producers=lane.spec.producers,
            profiles=lane.plain_lane,
        )
    )
    return sorted(found)


def _list_rows(
    lane: _Lane,
    connection: Connection,
    statuses: Sequence[str],
    limit: int,
    *,
    profile: str | None = None,
) -> Sequence[generator_runs.GeneratorItemRow]:
    """List queue rows of the lane and, for assembly, of its profile kind."""
    if lane.spec.step is StepName.ASSEMBLY and profile is not None:
        statuses = (
            (generator_runs.TEXT_READY,)
            if profile in lane.text_ready
            else (generator_runs.DOWNLOADED, generator_runs.TEXT_READY)
        )
    return generator_runs.list_by_status(
        connection,
        statuses,
        limit,
        profile=profile,
        run_kind=lane.spec.run_kind,
        producers=lane.spec.producers,
        profiles=lane.applicable,
    )
