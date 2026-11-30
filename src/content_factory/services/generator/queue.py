"""One tick of a local generator queue: text or assembly.

Both local steps share the same loop: release stale claims, take up to the
profile limit of queued items, run one item at a time and record one guard
outcome per profile. A transient item failure returns the item to its queue;
only a missing source, a broken profile or a broken recipe marks it failed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from loguru import logger

from content_factory.constants import PROFILES_DIR
from content_factory.db import generator_runs
from content_factory.db.steps import get_settings
from content_factory.exceptions.generator import GeneratorError, ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.database.port import Connection
from content_factory.schemas.steps.settings import StepMode, StepName, TickOutcome, TripVerdict
from content_factory.services.generator.postprocess import MissingSource
from content_factory.services.generator.profiles import _Profile, load_profile, profile_slug
from content_factory.services.steps.service import record_tick
from content_factory.utils.run_id import profile_run_dir

CLAIM_TTL = timedelta(minutes=30)
_STALE_ERROR = "захват просрочен: тик шага не завершился"
_ITEM_ERROR_LIMIT = 1000

ItemHandler = Callable[[_Profile, generator_runs.GeneratorItemRow, Path], Path | None]


@dataclass(frozen=True, slots=True)
class _Queue:
    """Statuses and transitions of one local step."""

    queued: str
    running: str
    claim: Callable[..., bool]
    mark: Callable[..., bool]
    release: Callable[..., bool]


_QUEUES = {
    StepName.TEXT: _Queue(
        queued=generator_runs.DOWNLOADED,
        running=generator_runs.TEXT_RUNNING,
        claim=generator_runs.claim_text,
        mark=generator_runs.mark_text_ready,
        release=generator_runs.release_text,
    ),
    StepName.ASSEMBLY: _Queue(
        queued=generator_runs.TEXT_READY,
        running=generator_runs.ASSEMBLING,
        claim=generator_runs.claim_assembly,
        mark=generator_runs.mark_assembled,
        release=generator_runs.release_assembly,
    ),
}


@dataclass(frozen=True, slots=True)
class TickReport:
    """Outcome of one queue tick across every profile."""

    step: StepName
    released: int = 0
    claimed: int = 0
    advanced: int = 0
    failed: int = 0
    skipped: int = 0
    tripped: tuple[str, ...] = ()

    def code(self) -> str:
        """Return a short flow result code."""
        if self.tripped:
            return f"trip:{self.tripped[0]}"
        if self.claimed == 0:
            return "disabled" if self.skipped and not self.released else "idle"
        if self.failed and not self.advanced:
            return f"failed:{self.failed}"
        if self.failed:
            return f"partial:{self.advanced}/{self.failed}"
        return f"done:{self.advanced}"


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
) -> TickReport:
    """Process one pass of a local queue and record the guard outcomes.

    Args:
        connection: Open connection to the operational database.
        step: ``text`` or ``assembly``.
        data_dir: Root ``app_data`` directory with profiles.
        output_dir: Root of generated runs.
        config: Global generator goal and threshold for missing settings rows.
        now: Moment of the tick.
        scheduled: True for an automatic schedule tick, False for a manual run.
        handler: Local work of one claimed item.

    Returns:
        Counters of the tick and the profiles whose guard tripped.
    """
    queue = _queues(step)
    moment = now.isoformat()
    stale_before = (now - CLAIM_TTL).isoformat()
    released = generator_runs.release_stale(
        connection,
        now=moment,
        stale_before=stale_before,
        error=_STALE_ERROR,
    )
    connection.commit()
    claimed = advanced = failed = skipped = 0
    tripped: list[str] = []
    for profile_id in generator_runs.list_profiles_by_status(connection, queue.queued):
        settings = get_settings(connection, profile_id, step, config)
        if scheduled and settings.mode is not StepMode.AUTO:
            record_tick(connection, settings, TickOutcome.SKIPPED, now=now)
            skipped += 1
            continue
        rows = generator_runs.list_by_status(
            connection,
            queue.queued,
            settings.limit,
            profile=profile_id,
        )
        if not rows:
            record_tick(connection, settings, TickOutcome.NEUTRAL, now=now)
            continue
        loaded = _load(profile_id, data_dir)
        if loaded is None:
            reason = f"профиль {profile_id} не найден или сломан"
            failed += _fail_rows(connection, queue.queued, rows, reason, moment)
            verdict = record_tick(connection, settings, TickOutcome.FAILED, now=now, error=reason)
            _trip(tripped, profile_id, verdict)
            continue
        try:
            outcome, own_claimed, own_advanced, own_failed = _process_rows(
                connection,
                queue=queue,
                rows=rows,
                profile=loaded,
                handler=handler,
                output_dir=output_dir,
                moment=moment,
            )
        except Exception as ex:  # one broken row must not stop the profile loop
            logger.bind(
                profile_id=profile_id,
                step=step.value,
                error=ex,
                error_type=type(ex).__name__,
            ).error("Тик шага {} профиля {} прерван", step.value, profile_id)
            outcome = TickOutcome.FAILED
            own_claimed = own_advanced = 0
            own_failed = len(rows)
        claimed += own_claimed
        advanced += own_advanced
        failed += own_failed
        error = _error_text(own_failed) if outcome is TickOutcome.FAILED else None
        verdict = record_tick(connection, settings, outcome, now=now, error=error)
        _trip(tripped, profile_id, verdict)
    return TickReport(
        step=step,
        released=released,
        claimed=claimed,
        advanced=advanced,
        failed=failed,
        skipped=skipped,
        tripped=tuple(tripped),
    )


def _process_rows(
    connection: Connection,
    *,
    queue: _Queue,
    rows: list[generator_runs.GeneratorItemRow],
    profile: _Profile,
    handler: ItemHandler,
    output_dir: Path,
    moment: str,
) -> tuple[TickOutcome, int, int, int]:
    """Claim and run the selected rows of one profile."""
    claimed = advanced = failed = 0
    for row in rows:
        if not queue.claim(
            connection,
            run_id=row.run_id,
            profile=row.profile,
            file=row.file,
            now=moment,
        ):
            continue
        connection.commit()
        claimed += 1
        try:
            _ensure_source(row)
            run_dir = profile_run_dir(
                output_dir,
                profile.language,
                profile_slug(profile),
                row.run_id,
            )
            final = handler(profile, row, run_dir)
            completed = (
                queue.mark(
                    connection,
                    run_id=row.run_id,
                    profile=row.profile,
                    file=row.file,
                    now=moment,
                )
                if final is None
                else queue.mark(
                    connection,
                    run_id=row.run_id,
                    profile=row.profile,
                    file=row.file,
                    final_path=str(final),
                    now=moment,
                )
            )
            connection.commit()
        except (MissingSource, ProfileError) as ex:
            generator_runs.mark_failed(
                connection,
                run_id=row.run_id,
                profile=row.profile,
                file=row.file,
                error=str(ex),
                now=moment,
            )
            connection.commit()
            failed += 1
            logger.bind(file=row.file, error=str(ex), error_type=type(ex).__name__).error(
                "Ролик не может быть обработан: {error}", error=ex
            )
        except Exception as ex:
            reason = f"{type(ex).__name__}: {ex}"
            queue.release(
                connection,
                run_id=row.run_id,
                profile=row.profile,
                file=row.file,
                error=reason,
                now=moment,
            )
            connection.commit()
            failed += 1
            logger.bind(
                file=row.file,
                step=queue.queued,
                error=str(ex),
                error_type=type(ex).__name__,
            ).warning("Ролик возвращён в очередь")
        else:
            if not completed:
                logger.bind(file=row.file, step=queue.queued).warning(
                    "Статус ролика изменился до завершения шага"
                )
                continue
            advanced += 1
    if advanced and failed == 0:
        return TickOutcome.SUCCESS, claimed, advanced, failed
    if advanced:
        return TickOutcome.PROGRESS, claimed, advanced, failed
    if failed:
        return TickOutcome.FAILED, claimed, advanced, failed
    return TickOutcome.NEUTRAL, claimed, advanced, failed


def _ensure_source(row: generator_runs.GeneratorItemRow) -> None:
    """Reject an item whose downloaded source is gone."""
    if not row.source_path:
        raise MissingSource(f"у ролика {row.file} не записан исходник")
    source = Path(row.source_path)
    if not source.is_file():
        raise MissingSource(f"исходник не найден: {source}")


def _load(profile_id: str, data_dir: Path) -> _Profile | None:
    """Load one profile, returning ``None`` when it is missing or broken."""
    try:
        return load_profile(profile_id, data_dir / PROFILES_DIR)
    except (GeneratorError, OSError, ValueError) as ex:
        logger.bind(
            profile_id=profile_id,
            error=ex,
            error_type=type(ex).__name__,
        ).error("Профиль шага не загрузился")
        return None


def _fail_rows(
    connection: Connection,
    status: str,
    rows: list[generator_runs.GeneratorItemRow],
    reason: str,
    moment: str,
) -> int:
    """Mark every selected row failed with the same reason."""
    failed = 0
    for row in rows:
        if row.status != status:
            continue
        generator_runs.mark_failed(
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


def _trip(tripped: list[str], profile_id: str, verdict: TripVerdict) -> None:
    """Record a guard trip of one profile."""
    if verdict.reason is not None:
        tripped.append(profile_id)


def _queues(step: StepName) -> _Queue:
    """Return the queue description of one local step.

    Raises:
        ValueError: The step is not a local queue step.
    """
    queue = _QUEUES.get(step)
    if queue is None:
        raise ValueError(f"шаг {step.value!r} не является локальной очередью")
    return queue


__all__ = ["CLAIM_TTL", "ItemHandler", "TickReport", "tick"]
