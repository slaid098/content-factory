"""Scheduled text step: one card per downloaded source."""

from __future__ import annotations

import random
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger
from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import (
    GeneratorSettings,
    get_settings,
    load_generator_settings,
    prepare_data_dirs,
)
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.generator_runs import GeneratorItemRow
from content_factory.flows.schedule import scheduled_run
from content_factory.schemas.steps.settings import StepName
from content_factory.services.generator import jade, texts
from content_factory.services.generator.postprocess import write_text
from content_factory.services.generator.profiles import _Profile
from content_factory.services.generator.queue import ItemHandler, tick


@flow(name="text_batch")
def text_batch(scheduled_tick: bool | None = None) -> str:
    """Выполнить один тик текстового шага и вернуть код исхода.

    Тик освобождает захваты старше 30 минут, берёт до ``limit`` партию
    очереди ``downloaded`` у каждого профиля и пишет их текст. Ошибка одного
    item'а возвращает его в очередь и не останавливает остальные. Профиль в
    режиме ``manual`` пропускается расписанием, но обрабатывается ручным
    запуском. Потерянный исходник и сломанный профиль сразу переводят item в
    ``failed``: повтор их не восстановит.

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
            step=StepName.TEXT,
            data_dir=settings.data_dir,
            output_dir=generator_settings.output_dir,
            config=runtime.generator,
            now=datetime.now(UTC),
            scheduled=scheduled,
            handler=_handler(generator_settings),
        )
    finally:
        connection.close()
    logger.bind(
        flow="text_batch",
        step=report.step.value,
        released=report.released,
        claimed=report.claimed,
        advanced=report.advanced,
        failed=report.failed,
        skipped=report.skipped,
        tripped=report.tripped,
    ).info("Текстовый шаг завершён")
    return report.code()


def _handler(settings: GeneratorSettings) -> ItemHandler:
    """Build the per-item text work with one writer, judge and random source."""
    writer = texts.TextClient(settings)
    judge = texts.TextClient(settings, model=settings.judge_model, temperature=0.0)
    rng = random.Random()  # noqa: S311 — prompt variety, not secrets

    def write(profile: _Profile, item: GeneratorItemRow, run_dir: Path) -> None:
        gate = jade.card_gate(profile, judge) if profile.jade else None
        write_text(profile, item, run_dir, writer, gate, rng)

    return write


__all__ = ["text_batch"]
