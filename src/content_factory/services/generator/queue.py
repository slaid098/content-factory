"""One tick of a local generator queue: text or assembly.

Both local steps share the same loop: release stale claims, take up to the
profile limit of queued items, run one item at a time and record one guard
outcome per profile. A transient item failure returns the item to its queue;
only a missing source, a broken profile or a broken recipe marks it failed.
Database operations are injected by the capsule entry, so this module stays
free of the database layer.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from loguru import logger

from content_factory.constants import PROFILES_DIR
from content_factory.exceptions.generator import GeneratorError, ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.generator.journal import RUN_KIND_UNIQ
from content_factory.schemas.generator.queue import QueueItem, TickReport
from content_factory.schemas.profiles.registry import ProductionMethod
from content_factory.schemas.steps.settings import (
    StepMode,
    StepName,
    StepSettings,
    TickOutcome,
    TripVerdict,
    block_of,
)
from content_factory.services.generator.postprocess import MissingSource
from content_factory.services.generator.profiles import (
    _Profile,
    load_profile,
    load_uniq_profile,
    profile_identity,
    profile_slug,
)
from content_factory.utils.run_id import profile_run_dir

CLAIM_TTL = timedelta(minutes=30)
_STALE_ERROR = "захват просрочен: тик шага не завершился"
_ITEM_ERROR_LIMIT = 1000
_ORPHAN_LOG_LIMIT = 50

ItemHandler = Callable[[_Profile, QueueItem, Path], Path | None]


@dataclass(frozen=True, slots=True)
class _QueueOps:
    """Database operations one queue tick depends on.

    The lane fields name the one consumer this tick serves. They are explicit:
    the same local step runs once for the generation lane and once for the
    uniq lane, and neither may touch the rows of the other.
    """

    run_kind: str
    producers: tuple[str, ...]
    step: StepName
    queued: tuple[str, ...]
    claim: Callable[..., bool]
    mark: Callable[..., bool]
    release: Callable[..., bool]
    mark_failed: Callable[..., None]
    release_stale: Callable[..., int]
    list_profiles: Callable[[Connection, Sequence[str]], list[str]]
    list_rows: Callable[..., Sequence[QueueItem]]
    list_orphans: Callable[[Connection, int], Sequence[QueueItem]]
    step_settings: Callable[..., StepSettings]
    record_tick: Callable[..., TripVerdict]


@dataclass(frozen=True, slots=True)
class _ProfileTick:
    """Counters and guard flag of one profile inside a tick."""

    outcome: TickOutcome
    claimed: int = 0
    advanced: int = 0
    failed: int = 0
    skipped: int = 0
    tripped: bool = False


def tick(
    connection: Connection,
    *,
    step: StepName,
    data_dir: Path,
    output_dir: Path,
    config: GeneratorConfig,
    now: datetime,
    scheduled: bool,
    handler: ItemHandler,
    ops: _QueueOps,
    uniq_output_dir: Path | None = None,
) -> TickReport:
    """Process one pass of a local queue and record the guard outcomes.

    Args:
        connection: Open connection to the operational database.
        step: ``text`` or ``assembly``.
        data_dir: Root ``app_data`` directory with profiles.
        output_dir: Root of generated runs.
        config: Global generator goal and threshold for missing settings rows.
        uniq_output_dir: Root of uniq runs; falls back to *output_dir*.
        now: Moment of the tick.
        scheduled: True for an automatic schedule tick, False for a manual run.
        handler: Local work of one claimed item.
        ops: Database operations of the step, built by the capsule entry.

    Returns:
        Counters of the tick and the profiles whose guard tripped.
    """
    moment = now.isoformat()
    _log_orphans(connection, ops)
    released = ops.release_stale(
        connection,
        now=moment,
        stale_before=(now - CLAIM_TTL).isoformat(),
        error=_STALE_ERROR,
    )
    connection.commit()
    profiles = ops.list_profiles(connection, ops.queued)
    results = [
        _tick_profile(
            connection,
            ops=ops,
            profile_id=profile_id,
            step=step,
            data_dir=data_dir,
            output_dir=output_dir,
            uniq_output_dir=uniq_output_dir,
            config=config,
            now=now,
            moment=moment,
            scheduled=scheduled,
            handler=handler,
        )
        for profile_id in profiles
    ]
    return TickReport(
        step=step,
        released=released,
        claimed=sum(item.claimed for item in results),
        advanced=sum(item.advanced for item in results),
        failed=sum(item.failed for item in results),
        skipped=sum(item.skipped for item in results),
        tripped=tuple(
            profile_id for profile_id, item in zip(profiles, results, strict=True) if item.tripped
        ),
    )


def _log_orphans(connection: Connection, ops: _QueueOps) -> None:
    """Report queue rows whose run kind cannot be identified.

    A JOIN would silently hide them and the item would wait forever. They are
    outside every lane by construction, so the tick only makes them visible.
    """
    orphans = ops.list_orphans(connection, _ORPHAN_LOG_LIMIT)
    if not orphans:
        return
    logger.bind(
        step=ops.step.value,
        run_kind=ops.run_kind,
        count=len(orphans),
        items=[f"{row.run_id}/{row.profile}/{row.file}" for row in orphans],
    ).warning(
        "Шаг {} линии {}: items без определимого run_kind не обрабатываются",
        ops.step.value,
        ops.run_kind,
    )


def _tick_profile(
    connection: Connection,
    *,
    ops: _QueueOps,
    profile_id: str,
    step: StepName,
    data_dir: Path,
    output_dir: Path,
    uniq_output_dir: Path | None,
    config: GeneratorConfig,
    now: datetime,
    moment: str,
    scheduled: bool,
    handler: ItemHandler,
) -> _ProfileTick:
    """Run one profile inside a tick and record its guard outcome."""
    settings = ops.step_settings(connection, profile_id, step, config)
    skipped = _skipped_tick(connection, ops, settings, now) if scheduled else None
    if skipped is not None:
        return skipped
    rows = ops.list_rows(
        connection,
        ops.queued,
        settings.limit,
        profile=profile_id,
    )
    if not rows:
        ops.record_tick(connection, settings, TickOutcome.NEUTRAL, now=now)
        return _ProfileTick(TickOutcome.NEUTRAL)
    loaded = load_step_profile(profile_id, data_dir)
    if loaded is None:
        return _failed_profile(connection, ops, settings, rows, profile_id, now, moment)
    if block_of(step) not in loaded.pipeline:
        return _ProfileTick(TickOutcome.SKIPPED, skipped=1)
    outcome, claimed, advanced, failed = _run_rows(
        connection,
        ops=ops,
        rows=rows,
        profile=loaded,
        handler=handler,
        output_dir=output_dir,
        uniq_output_dir=uniq_output_dir,
        moment=moment,
        step=step,
        profile_id=profile_id,
    )
    error = _error_text(failed) if outcome is TickOutcome.FAILED else None
    verdict = ops.record_tick(connection, settings, outcome, now=now, error=error)
    return _ProfileTick(
        outcome,
        claimed,
        advanced,
        failed,
        tripped=verdict.reason is not None,
    )


def _skipped_tick(
    connection: Connection,
    ops: _QueueOps,
    settings: StepSettings,
    now: datetime,
) -> _ProfileTick | None:
    """Skip an automatic tick of a profile that is not in auto mode."""
    if settings.mode is StepMode.AUTO:
        return None
    ops.record_tick(connection, settings, TickOutcome.SKIPPED, now=now)
    return _ProfileTick(TickOutcome.SKIPPED, skipped=1)


def _failed_profile(
    connection: Connection,
    ops: _QueueOps,
    settings: StepSettings,
    rows: Sequence[QueueItem],
    profile_id: str,
    now: datetime,
    moment: str,
) -> _ProfileTick:
    """Fail every selected row of a profile that cannot be loaded."""
    reason = f"профиль {profile_id} не найден или сломан"
    failed = _fail_rows(connection, ops, rows, reason, moment)
    verdict = ops.record_tick(connection, settings, TickOutcome.FAILED, now=now, error=reason)
    return _ProfileTick(
        TickOutcome.FAILED,
        failed=failed,
        tripped=verdict.reason is not None,
    )


def _run_rows(
    connection: Connection,
    *,
    ops: _QueueOps,
    rows: Sequence[QueueItem],
    profile: _Profile,
    handler: ItemHandler,
    output_dir: Path,
    uniq_output_dir: Path | None,
    moment: str,
    step: StepName,
    profile_id: str,
) -> tuple[TickOutcome, int, int, int]:
    """Process the rows of one profile; one broken row must not stop the loop."""
    try:
        return _process_rows(
            connection,
            ops=ops,
            rows=rows,
            profile=profile,
            handler=handler,
            output_dir=output_dir,
            uniq_output_dir=uniq_output_dir,
            moment=moment,
        )
    except Exception as ex:  # one broken row must not stop the profile loop
        logger.bind(
            profile_id=profile_id,
            step=step.value,
            error=ex,
            error_type=type(ex).__name__,
        ).error("Тик шага {} профиля {} прерван", step.value, profile_id)
        return TickOutcome.FAILED, 0, 0, len(rows)


def _process_rows(
    connection: Connection,
    *,
    ops: _QueueOps,
    rows: Sequence[QueueItem],
    profile: _Profile,
    handler: ItemHandler,
    output_dir: Path,
    uniq_output_dir: Path | None,
    moment: str,
) -> tuple[TickOutcome, int, int, int]:
    """Claim and run the selected rows of one profile."""
    results = [
        _process_row(
            connection,
            ops=ops,
            row=row,
            profile=profile,
            handler=handler,
            output_dir=output_dir,
            uniq_output_dir=uniq_output_dir,
            moment=moment,
        )
        for row in rows
    ]
    claimed = sum(1 for item in results if item[0])
    advanced = sum(1 for item in results if item[1])
    failed = sum(1 for item in results if item[2])
    if advanced and failed == 0:
        return TickOutcome.SUCCESS, claimed, advanced, failed
    if advanced:
        return TickOutcome.PROGRESS, claimed, advanced, failed
    if failed:
        return TickOutcome.FAILED, claimed, advanced, failed
    return TickOutcome.NEUTRAL, claimed, advanced, failed


def _process_row(
    connection: Connection,
    *,
    ops: _QueueOps,
    row: QueueItem,
    profile: _Profile,
    handler: ItemHandler,
    output_dir: Path,
    uniq_output_dir: Path | None,
    moment: str,
) -> tuple[bool, bool, bool]:
    """Claim and run one row; return ``(claimed, advanced, failed)``."""
    if not ops.claim(
        connection,
        run_id=row.run_id,
        profile=row.profile,
        file=row.file,
        now=moment,
    ):
        return False, False, False
    connection.commit()
    try:
        run_dir = _item_run_dir(row, profile, output_dir, uniq_output_dir)
        final = handler(profile, row, run_dir)
        completed = _finish_row(connection, ops, row, moment, final)
        connection.commit()
    except (MissingSource, ProfileError) as ex:
        _fail_item(connection, ops, row, ex, moment)
        return True, False, True
    except Exception as ex:
        _release_item(connection, ops, row, ex, moment)
        return True, False, True
    if not completed:
        logger.bind(file=row.file, step=ops.queued).warning(
            "Статус ролика изменился до завершения шага"
        )
        return True, False, False
    return True, True, False


def _item_run_dir(
    row: QueueItem,
    profile: _Profile,
    output_dir: Path,
    uniq_output_dir: Path | None,
) -> Path:
    """Ensure the source is present and return the run directory of an item."""
    ensure_source(row)
    root = (
        uniq_output_dir
        if uniq_output_dir is not None and row.run_kind == RUN_KIND_UNIQ
        else output_dir
    )
    return profile_run_dir(root, profile.language, profile_slug(profile), row.run_id)


def _finish_row(
    connection: Connection,
    ops: _QueueOps,
    row: QueueItem,
    moment: str,
    final: Path | None,
) -> bool:
    """Mark a processed row with its final artifact or as text-ready."""
    if final is None:
        return ops.mark(
            connection,
            run_id=row.run_id,
            profile=row.profile,
            file=row.file,
            now=moment,
        )
    return ops.mark(
        connection,
        run_id=row.run_id,
        profile=row.profile,
        file=row.file,
        final_path=str(final),
        now=moment,
    )


def _fail_item(
    connection: Connection,
    ops: _QueueOps,
    row: QueueItem,
    ex: Exception,
    moment: str,
) -> None:
    """Mark a row failed when its source or recipe can never be retried."""
    ops.mark_failed(
        connection,
        run_id=row.run_id,
        profile=row.profile,
        file=row.file,
        error=str(ex),
        now=moment,
    )
    connection.commit()
    logger.bind(file=row.file, error=str(ex), error_type=type(ex).__name__).error(
        "Ролик не может быть обработан: {error}", error=ex
    )


def _release_item(
    connection: Connection,
    ops: _QueueOps,
    row: QueueItem,
    ex: Exception,
    moment: str,
) -> None:
    """Return a row to its queue after a transient failure."""
    reason = f"{type(ex).__name__}: {ex}"
    ops.release(
        connection,
        run_id=row.run_id,
        profile=row.profile,
        file=row.file,
        error=reason,
        now=moment,
    )
    connection.commit()
    logger.bind(
        file=row.file,
        step=ops.step.value,
        error=str(ex),
        error_type=type(ex).__name__,
    ).warning("Ролик возвращён в очередь")


def ensure_source(row: QueueItem) -> None:
    """Reject an item whose recorded source is gone.

    A photo may have no background source at all: its assembly draws the
    opaque canvas of the profile. A recorded photo background is checked like
    a video source.

    Raises:
        MissingSource: The row records a source path whose file disappeared,
            or a video has no source at all.
    """
    if not row.source_path:
        if row.type == ContentType.PHOTO.value:
            return
        raise MissingSource(f"у ролика {row.file} не записан исходник")
    source = Path(row.source_path)
    if not source.is_file():
        raise MissingSource(f"исходник не найден: {source}")


def load_step_profile(profile_id: str, data_dir: Path) -> _Profile | None:
    """Load one profile for a local queue step without reading legacy text files."""
    root = data_dir / PROFILES_DIR
    try:
        identity = profile_identity(profile_id, root)
        if identity.method is ProductionMethod.UNIQUEIZATION:
            return load_uniq_profile(profile_id, root, text_from_db=True)
        return load_profile(profile_id, root, text_from_db=True)
    except (GeneratorError, OSError, ValueError) as ex:
        logger.bind(
            profile_id=profile_id,
            error=ex,
            error_type=type(ex).__name__,
        ).error("Профиль шага не загрузился")
        return None


def _fail_rows(
    connection: Connection,
    ops: _QueueOps,
    rows: Sequence[QueueItem],
    reason: str,
    moment: str,
) -> int:
    """Mark every selected row failed with the same reason."""
    failed = 0
    for row in rows:
        if row.status not in ops.queued:
            continue
        ops.mark_failed(
            connection,
            run_id=row.run_id,
            profile=row.profile,
            file=row.file,
            error=reason,
            now=moment,
        )
        failed += 1
    connection.commit()
    return failed


def _error_text(failed: int) -> str | None:
    """Return a bounded reason for a failed profile tick."""
    if not failed:
        return None
    return f"ошибок в тике: {failed}"[:_ITEM_ERROR_LIMIT]


__all__ = [
    "CLAIM_TTL",
    "ItemHandler",
    "_QueueOps",
    "TickReport",
    "ensure_source",
    "load_step_profile",
    "tick",
]
