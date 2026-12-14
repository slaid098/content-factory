"""Execution of one uniq batch under the uniq lock."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import GeneratorSettings
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db import generator_runs
from content_factory.db.connection import connect
from content_factory.db.lock import UNIQ_LOCK, lock_path, try_acquire
from content_factory.db.run_journal import RunJournalWriter
from content_factory.flows.shared.uniq import (
    ensure_output_root,
    missing_sources,
    preflight_reason,
)
from content_factory.flows.uniq_batch.prepare import (
    _UniqProfile,
    choose_run_id,
    pause_all,
)
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.generator.journal import RUN_KIND_UNIQ
from content_factory.schemas.generator.pipeline import (
    ArtifactKind,
    Layer,
    PipelineContext,
    PipelineResult,
)
from content_factory.schemas.generator.run import RunReport, RunStatus
from content_factory.schemas.generator.uniq_batch import BatchKind, UniqBatchOutcome
from content_factory.services import production
from content_factory.services.generator import profile_slug, write_report
from content_factory.utils.run_id import profile_run_dir

if TYPE_CHECKING:
    from collections.abc import Sequence

    from content_factory.schemas.generator.pipeline import Artifact

_LAYER = Layer("uniq", "uniq", (), ArtifactKind.VIDEO)
_CONTENT_TYPE = "video"
_STALE_REASON = "uniq run прерван предыдущим тиком"
_RETRY_SUPERSEDED = "retry_superseded"
_RUN_FILENAME = "run.json"


def supersede_retry_runs(data_dir: Path, settings: GeneratorSettings) -> int:
    """Close uniq retry runs of the previous tick before a new one starts.

    A retry run is not resumable work: its items and claims stay in the retry
    pool, and the next tick renders them under a fresh run id. The old run row
    is terminal only for itself: the item, its claim and the step guard are
    untouched, so a superseded run is neither a failure nor a reason to pause.

    The sweep holds the uniq lock for a moment. A busy lock means another uniq
    tick is already running; it swept at its own start, so this call skips.

    Args:
        data_dir: Root ``app_data`` directory.
        settings: Generator settings that name the uniq output root.

    Returns:
        Number of runs closed as superseded.
    """
    lock = try_acquire(lock_path(data_dir / DB_DIR, UNIQ_LOCK))
    if lock is None:
        return 0
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
        try:
            stale = [
                run
                for run in generator_runs.list_unfinished_runs(connection, run_kind=RUN_KIND_UNIQ)
                if run.status == generator_runs.RETRY
            ]
            moment = datetime.now(UTC).isoformat()
            for run in stale:
                generator_runs.finish_run(
                    connection,
                    run.run_id,
                    generator_runs.FAILED,
                    error=_RETRY_SUPERSEDED,
                    now=moment,
                )
            connection.commit()
        finally:
            connection.close()
    finally:
        lock.release()
    _sync_run_reports(settings.uniq_output_dir, stale)
    for run in stale:
        logger.bind(flow="uniq_batch", run_id=run.run_id).warning(
            "Uniq закрывает retry-run предыдущего тика: items ждут новый run"
        )
    return len(stale)


def _sync_run_reports(root: Path, runs: Sequence[generator_runs.GeneratorRunRow]) -> None:
    """Mark the stored ``run.json`` of superseded runs terminal.

    The report has no field for the run reason, so only its status and finish
    moment change. Items keep their retry status: the next run owns them.
    """
    finished_at = datetime.now(UTC).isoformat()
    for run in runs:
        for path in root.glob(f"*/*/{run.run_id}/{_RUN_FILENAME}"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as ex:
                logger.bind(run_id=run.run_id, path=str(path), error=str(ex)).warning(
                    "run.json вытесненного retry-рана не прочитан"
                )
                continue
            if not isinstance(payload, dict):
                continue
            payload["status"] = RunStatus.FAILED.value
            payload["finished_at"] = finished_at
            temporary = path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            temporary.replace(path)


def run_batch(
    data_dir: Path,
    settings: GeneratorSettings,
    loaded: tuple[_UniqProfile, ...],
    count: int,
) -> UniqBatchOutcome:
    """Run one uniq batch while the uniq lock is held.

    The caller has already chosen the profiles: a manual run names them
    explicitly and ignores the step mode and target, while the scheduled run
    passes the single candidate of its target gate. The batch itself checks
    the engine, the source queue and writes ``run_kind = uniq`` rows.
    """
    runtime = load_runtime_config(data_dir / CONFIG_DIR / CONFIG_FILENAME)
    reason = preflight_reason(settings, [profile.engine_profile for profile in loaded])
    now = datetime.now(UTC)
    if reason is not None:
        pause_all(data_dir, loaded, reason, runtime.generator, now)
        logger.bind(flow="uniq_batch", reason=reason).warning(
            "Uniq не запущен: preflight движка не пройден: {}", reason
        )
        return UniqBatchOutcome(BatchKind.PAUSED, f"preflight:{reason}")
    missing = missing_sources(
        data_dir,
        [(profile.name, profile.language) for profile in loaded],
    )
    if missing:
        logger.bind(flow="uniq_batch", profiles=missing).info(
            "Uniq не запущен: нет доступных источников у {}; исход no_sources",
            ", ".join(missing),
        )
        return UniqBatchOutcome(BatchKind.NO_SOURCES, f"no_sources:{','.join(missing)}")
    return _execute_batch(data_dir, settings, loaded, count, now, runtime.generator)


def _execute_batch(
    data_dir: Path,
    settings: GeneratorSettings,
    loaded: tuple[_UniqProfile, ...],
    count: int,
    now: datetime,
    config: GeneratorConfig,
) -> UniqBatchOutcome:
    """Write the run and render every planned uniq item."""
    run_settings = settings.model_copy(update={"output_dir": settings.uniq_output_dir})
    root = run_settings.output_dir
    ensure_output_root(root, subject="uniq")
    run_id = choose_run_id(root, data_dir, loaded, now)
    journal = RunJournalWriter(data_dir / DB_DIR / DB_FILENAME)
    _close_stale_runs(journal, data_dir)
    journal.start_run(
        run_id=run_id,
        profiles=[profile.name for profile in loaded],
        count=count,
        content_type=_CONTENT_TYPE,
        run_kind=RUN_KIND_UNIQ,
    )
    context = PipelineContext(
        profiles=loaded,
        count=count,
        data_dir=data_dir,
        settings=run_settings,
        run_id=run_id,
        now=now,
        journal=journal,
    )
    result = _run_pipeline(journal, context, run_id)
    reports = [production.build_report(profile, (_LAYER,), context, result) for profile in loaded]
    _write_reports(root, loaded, run_id, reports)
    status = _batch_status(reports)
    journal.finish_run(run_id, status)
    incompatibility = _incompatibility(result)
    if incompatibility is not None:
        pause_all(data_dir, loaded, incompatibility, config, now)
    generated, failed = _totals(reports)
    logger.bind(
        flow="uniq_batch",
        run_id=run_id,
        status=status,
        generated=generated,
        failed=failed,
        profiles=[profile.name for profile in loaded],
    ).info("Партия uniq завершена")
    if incompatibility is not None:
        return UniqBatchOutcome(BatchKind.PAUSED, f"paused:{incompatibility}")
    return UniqBatchOutcome(
        BatchKind.RUN,
        f"run={run_id} status={status} generated={generated} failed={failed}",
        status=status,
        generated=generated,
        failed=failed,
    )


def _run_pipeline(
    journal: RunJournalWriter,
    context: PipelineContext,
    run_id: str,
) -> PipelineResult:
    """Run the uniq layer and close the journal row when the pipeline raises."""
    try:
        return production.run_pipeline(
            context,
            (_LAYER,),
            producers=production.default_producers(),
        )
    except BaseException as ex:
        journal.finish_run(run_id, RunStatus.FAILED.value, str(ex))
        raise


def _write_reports(
    root: Path,
    loaded: Sequence[_UniqProfile],
    run_id: str,
    reports: Sequence[RunReport],
) -> None:
    """Write one run report per profile into its uniq run directory."""
    for profile, report in zip(loaded, reports, strict=True):
        run_dir = profile_run_dir(root, profile.language, profile_slug(profile), run_id)
        write_report(run_dir, report)


def _totals(reports: Sequence[RunReport]) -> tuple[int, int]:
    """Return the generated and failed item counts of a batch."""
    return (
        sum(report.totals.generated for report in reports),
        sum(report.totals.failed for report in reports),
    )


def _close_stale_runs(journal: RunJournalWriter, data_dir: Path) -> None:
    """Close uniq rows left running by an interrupted previous tick.

    The uniq lock is held here, so no other uniq flow owns these rows. The
    generation recovery never sees them: it resumes only generation rows. A
    retry row is not stale work: :func:`supersede_retry_runs` already closed
    it, and its items wait for the new run.
    """
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        stale = [
            run
            for run in generator_runs.list_unfinished_runs(connection, run_kind=RUN_KIND_UNIQ)
            if run.status == generator_runs.RUNNING
        ]
    finally:
        connection.close()
    for run in stale:
        journal.finish_run(run.run_id, RunStatus.FAILED.value, _STALE_REASON)
        logger.bind(flow="uniq_batch", run_id=run.run_id).warning(
            "Uniq закрывает зависший run предыдущего тика"
        )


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
        if production.is_incompatibility(failure.reason):
            return failure.reason
    for outcome in result.layers:
        for artifact in outcome.produced:
            if _failed_artifact(artifact) and production.is_incompatibility(
                str(artifact.meta.get("error"))
            ):
                return str(artifact.meta.get("error"))
    return None


def _failed_artifact(artifact: Artifact) -> bool:
    """Return whether an artifact names a permanent producer failure."""
    return artifact.meta.get("status") == "failed"


__all__ = ["run_batch", "supersede_retry_runs"]
