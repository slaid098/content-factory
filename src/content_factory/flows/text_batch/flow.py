"""Scheduled text step: one saved card per downloaded item."""

from __future__ import annotations

from collections.abc import Callable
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
from content_factory.db.errors import DatabaseError
from content_factory.db.generator_texts import save_text
from content_factory.flows.schedule.flow import scheduled_run
from content_factory.schemas.database.port import Connection
from content_factory.schemas.generator.text import TextProvenance
from content_factory.schemas.steps.settings import StepName
from content_factory.services.generator import make_text_handler, tick


def _recorder(connection: Connection) -> Callable[[TextProvenance], None]:
    """Bind the provenance insert to the connection already open in the tick.

    A database failure never fails the text item: the card and its sidecar are
    already on disk. The connection is rolled back best-effort, so the next
    status update of the tick starts from a clean transaction.
    """

    def record(provenance: TextProvenance) -> None:
        try:
            save_text(connection, provenance)
        except DatabaseError as ex:
            logger.bind(
                run_id=provenance.run_id,
                profile=provenance.profile,
                file=provenance.file,
                error=str(ex),
                error_type=type(ex).__name__,
            ).warning("Provenance текста не записана")
            _rollback(connection, provenance)

    return record


def _rollback(connection: Connection, provenance: TextProvenance) -> None:
    """Roll back the shared connection after a failed provenance insert."""
    try:
        connection.rollback()
    except DatabaseError as ex:
        logger.bind(
            run_id=provenance.run_id,
            profile=provenance.profile,
            file=provenance.file,
            error=str(ex),
            error_type=type(ex).__name__,
        ).warning("Соединение не откатилось после ошибки provenance")


@flow(name="text_batch")
def text_batch(
    run_kind: str,
    producers: str,
    step: str = StepName.TEXT.value,
    scheduled_tick: bool | None = None,
) -> str:
    """Выполнить один тик текстового шага и вернуть код исхода.

    Тик обслуживает одну явную линию: ``generation`` или ``uniq``. Он
    освобождает захваты старше 30 минут, берёт до ``limit`` партию очереди
    ``downloaded`` у каждого применимого профиля и пишет их текст. Ошибка
    одного item'а возвращает его в очередь и не останавливает остальные.
    Профиль в режиме ``manual`` пропускается расписанием, но обрабатывается
    ручным запуском. Потерянный исходник и сломанный профиль сразу переводят
    item в ``failed``: повтор их не восстановит. Карточки, темы, проверки и
    настройки писателя берутся из БД; карточка без принятого вердикта в сток
    не попадает.

    Args:
        run_kind: Линия очереди: ``generation`` или ``uniq``.
        producers: Продюсеры линии строкой через запятую, как в deployment.
        step: Имя шага deployment; у этого flow только ``text``.
        scheduled_tick: Явный признак расписания для тестов; ``None`` —
            определить по текущему flow run Prefect.
    """
    if step != StepName.TEXT.value:
        raise ValueError(f"text_batch обслуживает только шаг text, получен {step!r}")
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
            run_kind=run_kind,
            producers=producers,
            data_dir=settings.data_dir,
            output_dir=generator_settings.output_dir,
            config=runtime.generator,
            now=datetime.now(UTC),
            scheduled=scheduled,
            uniq_output_dir=generator_settings.uniq_output_dir,
            handler=make_text_handler(
                generator_settings,
                connection=connection,
                record=_recorder(connection),
            ),
        )
    finally:
        connection.close()
    logger.bind(
        flow="text_batch",
        step=report.step.value,
        run_kind=run_kind,
        released=report.released,
        claimed=report.claimed,
        advanced=report.advanced,
        failed=report.failed,
        skipped=report.skipped,
        tripped=report.tripped,
    ).info("Текстовый шаг завершён")
    return report.code()


__all__ = ["text_batch"]
