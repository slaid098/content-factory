"""Scheduled refill of supplier raw-pool goals."""

from __future__ import annotations

from loguru import logger
from prefect import flow

from content_factory.config.settings import get_settings, prepare_data_dirs
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.services.suppliers.refill import run_supplier_refill
from content_factory.services.suppliers.registry import list_suppliers


@flow(name="supplier_refill")
def supplier_refill() -> str:
    """Выполнить один тик добора сырого пула поставщиков и вернуть код.

    Для каждого поставщика и варианта считаются свободное сырьё без claim и
    pending-элементы очереди владельца ``supplier/<id>``. Нехватка до цели
    ставится в очередь монотонными ключами ``refill-<seq:06d>``; повторный
    тик не создаёт дублей, пока pending закрывает цель.
    """
    settings = get_settings()
    prepare_data_dirs(settings)
    suppliers = list_suppliers(settings.data_dir)
    connection = connect(settings.data_dir / DB_DIR / DB_FILENAME)
    try:
        created = run_supplier_refill(
            connection,
            settings.data_dir,
            suppliers=suppliers,
        )
    finally:
        connection.close()
    code = "enqueued" if created else "idle"
    logger.bind(result=code, created=created, suppliers=len(suppliers)).info(
        "Добор поставщиков завершён: {} (создано {})", code, created
    )
    return code


__all__ = ["supplier_refill"]
