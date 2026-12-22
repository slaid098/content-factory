"""Scheduled tick of recipe and supplier steps whose cubes do local work."""

from __future__ import annotations

from loguru import logger
from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import get_settings, prepare_data_dirs
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.flows.schedule.flow import scheduled_run
from content_factory.schemas.cubes.contract import WorkType
from content_factory.schemas.steps.tick import RecipeTickReport
from content_factory.services.cubes import ItemStatePort, default_registry
from content_factory.services.steps import (
    build_cube_context,
    build_supplier_cube_context,
    run_recipe_tick,
    run_supplier_tick,
)

_FLOW = "local_tick"
_WORK_TYPE = WorkType.LOCAL


@flow(name="local_tick")
def local_tick(
    scheduled_tick: bool | None = None,
    profile: str | None = None,
    step: str | None = None,
    supplier: str | None = None,
) -> str:
    """Выполнить один тик шагов рецептов и поставщиков с локальной работой.

    Автоматический тик проходит профили и поставщиков, уважает режим шага и
    пишет исход в guard; ручной запуск (в том числе с фильтрами профиля или
    поставщика и шага) выполняет шаг даже в ``manual`` и не меняет настройки и
    состояние guard. Фильтры ``profile`` и ``supplier`` взаимоисключающие.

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
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    scheduled = scheduled_run() if scheduled_tick is None else scheduled_tick
    connection = connect(settings.data_dir / DB_DIR / DB_FILENAME)
    state = ItemStatePort()
    try:
        profile_report = RecipeTickReport()
        if supplier is None:
            profile_report = run_recipe_tick(
                connection,
                data_dir=settings.data_dir,
                work_type=_WORK_TYPE,
                config=runtime.generator,
                scheduled=scheduled,
                profile=profile,
                step=step,
                registry=default_registry(),
                context_factory=lambda profile_info: build_cube_context(
                    settings.data_dir, profile_info, state
                ),
            )
        supplier_report = RecipeTickReport()
        if profile is None:
            supplier_report = run_supplier_tick(
                connection,
                data_dir=settings.data_dir,
                work_type=_WORK_TYPE,
                config=runtime.generator,
                scheduled=scheduled,
                supplier=supplier,
                step=step,
                registry=default_registry(),
                context_factory=lambda supplier_info: build_supplier_cube_context(
                    settings.data_dir, supplier_info, state
                ),
            )
        report = RecipeTickReport(results=profile_report.results + supplier_report.results)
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
    ).info("Тик локальных шагов завершён: {}", code)
    return code


__all__ = ["local_tick"]
