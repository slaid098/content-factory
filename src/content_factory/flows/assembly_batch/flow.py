"""Scheduled assembly step: mix a text-ready source and publish it."""

from __future__ import annotations

from datetime import UTC, datetime

from loguru import logger
from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import (
    get_settings,
    load_generator_settings,
    prepare_data_dirs,
)
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.flows.schedule.flow import scheduled_run
from content_factory.schemas.steps.settings import StepName
from content_factory.services.generator import make_assembly_handler, tick


@flow(name="assembly_batch")
def assembly_batch(
    run_kind: str,
    producers: str,
    step: str = StepName.ASSEMBLY.value,
    scheduled_tick: bool | None = None,
) -> str:
    """Выполнить один тик сборки и вернуть код исхода.

    Тик обслуживает одну явную линию: ``generation`` или ``uniq``. Он
    освобождает захваты старше 30 минут, берёт до ``limit`` партию очереди
    ``text_ready`` (или ``downloaded`` у профиля без блока ``text``) каждого
    применимого профиля и собирает каждый item по его типу: видео — карточка,
    музыка, кодек и проверка mp4; фото — JPEG с подписью и проверка размера.
    Готовое публикуется в сток. Ошибка одного item'а возвращает его в очередь
    и не останавливает остальные; потерянный исходник и сломанный рецепт сразу
    переводят item в ``failed``. Профиль в режиме ``manual`` пропускается
    расписанием, но обрабатывается ручным запуском.

    Args:
        run_kind: Линия очереди: ``generation`` или ``uniq``.
        producers: Продюсеры линии строкой через запятую, как в deployment.
        step: Имя шага deployment; у этого flow только ``assembly``.
        scheduled_tick: Явный признак расписания для тестов; ``None`` —
            определить по текущему flow run Prefect.
    """
    if step != StepName.ASSEMBLY.value:
        raise ValueError(f"assembly_batch обслуживает только шаг assembly, получен {step!r}")
    settings = get_settings()
    prepare_data_dirs(settings)
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    generator_settings = load_generator_settings()
    scheduled = scheduled_run() if scheduled_tick is None else scheduled_tick
    connection = connect(settings.data_dir / DB_DIR / DB_FILENAME)
    try:
        report = tick(
            connection,
            step=StepName.ASSEMBLY,
            run_kind=run_kind,
            producers=producers,
            data_dir=settings.data_dir,
            output_dir=generator_settings.output_dir,
            config=runtime.generator,
            now=datetime.now(UTC),
            scheduled=scheduled,
            uniq_output_dir=generator_settings.uniq_output_dir,
            handler=make_assembly_handler(settings.data_dir),
        )
    finally:
        connection.close()
    logger.bind(
        flow="assembly_batch",
        step=report.step.value,
        run_kind=run_kind,
        released=report.released,
        claimed=report.claimed,
        advanced=report.advanced,
        failed=report.failed,
        skipped=report.skipped,
        tripped=report.tripped,
    ).info("Шаг сборки завершён")
    return report.code()


__all__ = ["assembly_batch"]
