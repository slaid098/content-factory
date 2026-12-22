"""Scheduled tick of recipe and supplier steps whose cubes do GPU generation work."""

from __future__ import annotations

from loguru import logger
from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import (
    Settings,
    get_settings,
    prepare_data_dirs,
)
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.lock import GENERATOR_LOCK, lock_path, try_acquire
from content_factory.flows.schedule.flow import scheduled_run
from content_factory.schemas.cubes.contract import WorkType
from content_factory.services.cubes import default_registry
from content_factory.services.steps import run_generate_tick

_FLOW = "generate_tick"
_WORK_TYPE = WorkType.GENERATE
_BUSY = "generator_busy"


@flow(name="generate_tick")
def generate_tick(
    scheduled_tick: bool | None = None,
    profile: str | None = None,
    step: str | None = None,
    supplier: str | None = None,
) -> str:
    """Выполнить один тик GPU-шагов рецептов и поставщиков и вернуть код исхода.

    Весь проход идёт под общим ``GENERATOR_LOCK``: занятый lock означает
    живую генерацию, и flow выходит с ``generator_busy``, не захватывая
    элементы и не трогая серверы. Автоматический тик пропускает шаги в
    режиме ``manual`` и пишет исход в guard; ручной проход выполняет шаг
    даже в ``manual`` и не меняет настройки и guard. Серверы, открытые или
    подхваченные за проход, гасятся подтверждённым ``destroy`` в ``finally``.
    Фильтры ``profile`` и ``supplier`` взаимоисключающие.

    Args:
        scheduled_tick: Явный признак расписания для тестов; ``None`` —
            определить по текущему flow run Prefect.
        profile: Необязательный безопасный фильтр профиля ``category/name``.
        step: Необязательный id шага рецепта.
        supplier: Необязательный безопасный фильтр поставщика.
    """
    if profile is not None and supplier is not None:
        raise ValueError("фильтры profile и supplier взаимоисключающие")
    settings = get_settings()
    prepare_data_dirs(settings)
    lock = try_acquire(lock_path(settings.data_dir / DB_DIR, GENERATOR_LOCK))
    if lock is None:
        logger.bind(
            flow=_FLOW,
            profile=profile,
            supplier=supplier,
            step=step,
            result=_BUSY,
        ).info("Тик GPU-шагов пропущен: генератор занят, исход {}", _BUSY)
        return _BUSY
    try:
        return _run(settings, scheduled_tick, profile, step, supplier)
    finally:
        lock.release()


def _run(
    settings: Settings,
    scheduled_tick: bool | None,
    profile: str | None,
    step: str | None,
    supplier: str | None,
) -> str:
    """Open the database and runtime config, then run one generate pass."""
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    scheduled = scheduled_run() if scheduled_tick is None else scheduled_tick
    connection = connect(settings.data_dir / DB_DIR / DB_FILENAME)
    try:
        report = run_generate_tick(
            connection,
            data_dir=settings.data_dir,
            config=runtime.generator,
            scheduled=scheduled,
            profile=profile,
            supplier=supplier,
            step=step,
            registry=default_registry(),
        )
    finally:
        connection.close()
    code = report.code()
    logger.bind(
        flow=_FLOW,
        work_type=_WORK_TYPE.value,
        profile=profile,
        supplier=supplier,
        step=step,
        scheduled=scheduled,
        result=code,
        steps=len(report.results),
    ).info("Тик GPU-шагов завершён: {}", code)
    return code


__all__ = ["generate_tick"]
