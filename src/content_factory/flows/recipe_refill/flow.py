"""Scheduled refill of recipe profile queues."""

from __future__ import annotations

from loguru import logger
from prefect import flow

from content_factory.config.settings import get_settings, prepare_data_dirs
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.services.profiles import list_profiles
from content_factory.services.profiles.recipe_refill import run_recipe_refill


@flow(name="recipe_refill")
def recipe_refill() -> str:
    """Выполнить один тик добора очереди рецептурных профилей и вернуть код.

    Участвуют профили с непустым ``recipe.variants`` и сохранённой строкой
    настроек ``generation`` в режиме ``auto`` с положительной целью и порогом
    ниже цели. Для каждого типа контента готовый сток и pending-элементы
    очереди проверяются вместе; нехватка распределяется по вариантам этого
    типа монотонными ключами ``refill-<type>-<seq:06d>``.
    """
    settings = get_settings()
    prepare_data_dirs(settings)
    profiles = list_profiles(settings.data_dir)
    connection = connect(settings.data_dir / DB_DIR / DB_FILENAME)
    try:
        created = run_recipe_refill(connection, settings.data_dir, profiles)
    finally:
        connection.close()
    code = "enqueued" if created else "idle"
    logger.bind(result=code, created=created, profiles=len(profiles)).info(
        "Добор рецептурных профилей завершён: {} (создано {})", code, created
    )
    return code


__all__ = ["recipe_refill"]
