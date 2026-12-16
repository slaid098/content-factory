"""Scheduled uniq QC: check rendered copies before they reach local queues."""

from __future__ import annotations

from datetime import UTC, datetime

from loguru import logger
from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import get_settings, prepare_data_dirs
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME
from content_factory.flows.schedule.flow import scheduled_run
from content_factory.services.production.uniq_qc import (
    resolve_profiles,
    run_qc,
    scheduled_profiles,
)


@flow(name="uniq_qc")
def uniq_qc(
    profiles: str = "",
    scheduled_tick: bool | None = None,
    allow_unchecked_content_id: bool = False,
) -> str:
    """Run one QC tick of the uniq copies and return its outcome code.

    A scheduled tick checks only profiles whose QC step is ``auto``; a manual
    run names its profiles explicitly and ignores the mode. Every check is
    leased, so a crashed worker is reclaimed by the next tick. A passed copy
    is released to the text queue or directly to assembly according to the
    profile pipeline; a poor copy returns to the uniq producer, and a
    transient read error is checked again without leaving ``qc_pending``.

    Args:
        profiles: Comma-separated profile ids of a manual run.
        scheduled_tick: Explicit schedule flag for tests; ``None`` — detect
            the current Prefect flow run with :func:`scheduled_run`.
        allow_unchecked_content_id: Explicit manual canary flag; when true a
            stub Content ID verdict is accepted with the ``not_checked`` mark.

    Returns:
        A short outcome code for the Prefect run.
    """
    settings = get_settings()
    prepare_data_dirs(settings)
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    scheduled = scheduled_run() if scheduled_tick is None else scheduled_tick
    selected = (
        scheduled_profiles(settings.data_dir, runtime.generator)
        if scheduled
        else resolve_profiles(settings.data_dir, profiles)
    )
    if not selected:
        logger.bind(flow="uniq_qc").info(
            "QC uniq не запущен: нет auto-профиля shorts+uniqueization; исход qc_idle"
        )
        return "qc_idle"
    report = run_qc(
        settings.data_dir,
        selected,
        config=runtime.generator,
        now=datetime.now(UTC),
        scheduled=scheduled,
        allow_unchecked_content_id=allow_unchecked_content_id,
    )
    logger.bind(
        flow="uniq_qc",
        profiles=[profile.id for profile in selected],
        passed=report.passed,
        retried=report.retried,
        failed=report.failed,
    ).info("Шаг QC uniq завершён")
    return report.code()


__all__ = ["uniq_qc"]
