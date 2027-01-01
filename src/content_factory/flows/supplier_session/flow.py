"""Manual or scheduled supplier run session under the generator lock.

The flow is the same for a manual start from the API and for an automatic
schedule. It takes the whole ``GENERATOR_LOCK`` of the run: while the session
is alive, the GPU ticks and generator recovery see the lock busy and return
``generator_busy`` instead of renting a second set of servers. A scheduled run
serves only suppliers whose session step is in ``auto``; a manual run works
even in ``manual`` and never touches the guard or the mode.
"""

from __future__ import annotations

from loguru import logger
from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import (
    Settings,
    get_settings,
    load_generator_settings,
    prepare_data_dirs,
)
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.lock import GENERATOR_LOCK, lock_path, try_acquire
from content_factory.flows.schedule.flow import scheduled_run
from content_factory.schemas.suppliers.session import SessionSettings
from content_factory.services.cubes import default_registry
from content_factory.services.steps import build_supplier_cube_context
from content_factory.services.suppliers import run_supplier_session

_FLOW = "supplier_session"
_BUSY = "generator_busy"


@flow(name="supplier_session")
def supplier_session(
    scheduled_tick: bool | None = None,
    supplier: str | None = None,
) -> str:
    """Выполнить одну сессию поставщиков и вернуть код исхода.

    Сессия берёт общий ``GENERATOR_LOCK`` на весь запуск, группирует
    поставщиков по профилю сервера из их данных, поднимает не больше
    ``max_servers`` воркеров и держит один сервер на воркер. Сервер
    уничтожается в ``finally`` воркера сразу после ``items_per_server``
    принятых единиц, без ожидания idle-лиза. Автоматический запуск обслуживает
    только поставщиков с шагом ``session`` в режиме ``auto``; ручной работает
    всегда.

    Args:
        scheduled_tick: Явный признак расписания для тестов; ``None`` —
            определить по текущему flow run Prefect.
        supplier: Необязательный безопасный фильтр поставщика.
    """
    settings = get_settings()
    prepare_data_dirs(settings)
    lock = try_acquire(lock_path(settings.data_dir / DB_DIR, GENERATOR_LOCK))
    if lock is None:
        logger.bind(flow=_FLOW, supplier=supplier, result=_BUSY).info(
            "Сессия поставщиков пропущена: генератор занят, исход {}", _BUSY
        )
        return _BUSY
    try:
        return _run(settings, scheduled_tick, supplier)
    finally:
        lock.release()


def _run(
    settings: Settings,
    scheduled_tick: bool | None,
    supplier: str | None,
) -> str:
    """Open the database and runtime config, then run one session."""
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    scheduled = scheduled_run() if scheduled_tick is None else scheduled_tick
    generator = load_generator_settings()
    connection = connect(settings.data_dir / DB_DIR / DB_FILENAME)
    try:
        report = run_supplier_session(
            connection,
            data_dir=settings.data_dir,
            config=runtime.generator,
            session=SessionSettings.from_generator(generator),
            scheduled=scheduled,
            supplier=supplier,
            registry=default_registry(),
            context_factory=lambda supplier, servers: build_supplier_cube_context(
                settings.data_dir, supplier, servers=servers
            ),
        )
    finally:
        connection.close()
    code = report.code
    logger.bind(
        flow=_FLOW,
        supplier=supplier,
        scheduled=scheduled,
        result=code,
        groups=len(report.groups),
        workers=report.workers,
        accepted=report.accepted,
        rejected=report.rejected,
        failed=report.failed,
        need=report.need_accepted,
    ).info("Сессия поставщиков завершена: {}", code)
    return code


__all__ = ["supplier_session"]
