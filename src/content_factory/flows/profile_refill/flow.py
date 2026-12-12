"""Scheduled refill of auto generator profiles with the step guard."""

from __future__ import annotations

from collections.abc import Callable

from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import get_settings, prepare_data_dirs
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.flows.profile_refill.refill import run_tick
from content_factory.schemas.content.delivery import ContentType
from content_factory.services.profiles import list_profiles


@flow(name="profile_refill")
def profile_refill(
    starter: Callable[[str, int, ContentType], None] | None = None,
    uniq_starter: Callable[[str, int], None] | None = None,
) -> str:
    """Выполнить один тик добора профилей и вернуть код исхода.

    Участвуют профили с режимом ``auto`` и положительной целью. Для
    генерации профили перебираются по id и проверяются по остатку видео и
    фото: первый профиль, у которого остаток не выше порога, запускает
    ``generate_batch`` на нехватку до цели ровно для одного типа контента.
    Внутри профиля видео проверяется раньше фото.

    Независимо от решения генерации canary-профиль с ``uniq`` в ``auto``,
    остатком не выше порога и доступными source запускает ``uniq_batch``;
    решение генерации этим не подменяется. Общий тик остаётся один, а у
    uniq свой lock и свой output namespace.

    Каждый исход записывается в guard шага: запуск — успех, пустой тик —
    прогресс, занятый шаг — нейтральный тик, ошибка запуска — провал,
    выключенный добор — пропуск (``SKIPPED``). Тик с непустой нехваткой, где
    сток не вырос с прошлой синхронизации, — простой. Достигнутый предел
    переводит пару ``(профиль, шаг)`` в ``manual`` и отправляет алерт; исход
    тогда ``trip:<профиль>``.

    Args:
        starter: Запуск партии ``starter(profile_id, count, content_type)``;
            по умолчанию создаёт flow run ``generate_batch`` и не ждёт его
            конца.
        uniq_starter: Запуск canary ``uniq_starter(profile_id, count)``; по
            умолчанию создаёт flow run ``uniq_batch``.
    """
    settings = get_settings()
    prepare_data_dirs(settings)
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    profiles = list_profiles(settings.data_dir)
    connection = connect(settings.data_dir / DB_DIR / DB_FILENAME)
    try:
        return run_tick(
            connection,
            settings,
            profiles,
            runtime.generator,
            starter,
            uniq_starter,
        )
    finally:
        connection.close()


__all__ = ["profile_refill"]
