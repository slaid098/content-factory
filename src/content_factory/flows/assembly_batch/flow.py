"""Scheduled assembly step: mix a text-ready source and publish it."""

from __future__ import annotations

import random
from datetime import UTC, datetime
from pathlib import Path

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
from content_factory.db.generator_runs import GeneratorItemRow
from content_factory.flows.schedule import scheduled_run
from content_factory.schemas.steps.settings import StepName
from content_factory.services.generator.postprocess import assemble
from content_factory.services.generator.profiles import _Profile
from content_factory.services.generator.queue import ItemHandler, tick


@flow(name="assembly_batch")
def assembly_batch(scheduled_tick: bool | None = None) -> str:
    """Выполнить один тик сборки и вернуть код исхода.

    Тик освобождает захваты старше 30 минут, берёт до ``limit`` партию
    очереди ``text_ready`` у каждого профиля, накладывает карточку и музыку,
    проверяет mp4 и публикует ролик в сток. Ошибка одного item'а возвращает
    его в очередь и не останавливает остальные; потерянный исходник и сломанный
    рецепт сразу переводят item в ``failed``. Профиль в режиме ``manual``
    пропускается расписанием, но обрабатывается ручным запуском.

    Args:
        scheduled_tick: Явный признак расписания для тестов; ``None`` —
            определить по текущему flow run Prefect.
    """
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
            data_dir=settings.data_dir,
            output_dir=generator_settings.output_dir,
            config=runtime.generator,
            now=datetime.now(UTC),
            scheduled=scheduled,
            handler=_handler(settings.data_dir),
        )
    finally:
        connection.close()
    logger.bind(
        flow="assembly_batch",
        step=report.step.value,
        released=report.released,
        claimed=report.claimed,
        advanced=report.advanced,
        failed=report.failed,
        skipped=report.skipped,
        tripped=report.tripped,
    ).info("Шаг сборки завершён")
    return report.code()


def _handler(data_dir: Path) -> ItemHandler:
    """Build the per-item assembly work with one random source."""
    rng = random.Random()  # noqa: S311 — music variety, not secrets

    def assemble_one(profile: _Profile, item: GeneratorItemRow, run_dir: Path) -> Path:
        return assemble(profile, item, run_dir, rng, data_dir)

    return assemble_one


__all__ = ["assembly_batch"]
