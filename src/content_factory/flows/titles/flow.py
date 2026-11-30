"""Scheduled title generation flow."""

from __future__ import annotations

from loguru import logger
from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import (
    Settings,
    get_settings,
    load_titles_settings,
    prepare_data_dirs,
)
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.runtime_state import load_alert_times, save_alert_time
from content_factory.exceptions.errors import ConfigError
from content_factory.schemas.notify.alert import AlertKind
from content_factory.services.notify.service import send_critical
from content_factory.services.titles import assign_titles


@flow(name="titles")
def titles() -> str:
    """Назначить названия стоковым видео и вернуть код исхода."""
    settings = get_settings()
    prepare_data_dirs(settings)
    titles_settings = load_titles_settings()
    if titles_settings.api_key is None:
        logger.bind(flow="titles").error("titles: OPENAI_API_KEY не задан")
        return "disabled"
    result = assign_titles(settings.data_dir, titles_settings)
    logger.bind(
        candidates=result.candidates,
        titled=result.titled,
        skipped=result.skipped,
        failed=result.failed,
        stuck=result.stuck,
    ).info(
        "Названия: сохранено {}, пропущено {}, ошибок {}, застряло {}",
        result.titled,
        result.skipped,
        result.failed,
        len(result.stuck),
    )
    if result.stuck:
        _notify_stuck(settings, result.stuck)
    return (
        f"titled={result.titled} skipped={result.skipped} "
        f"failed={result.failed} stuck={len(result.stuck)}"
    )


def _notify_stuck(settings: Settings, stuck: tuple[str, ...]) -> None:
    """Send one critical alert about files stuck without a title, best effort."""
    text = f"названия не получили {len(stuck)} файлов; первый: {stuck[0]}"
    try:
        runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
        connection = connect(settings.data_dir / DB_DIR / DB_FILENAME)
    except (OSError, ConfigError, DatabaseError) as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось подготовить алерт о названиях"
        )
        return
    try:
        sent = send_critical(
            AlertKind.TITLES_STUCK,
            text,
            settings=settings,
            last_sent=load_alert_times(connection),
            cooldown=runtime.alerts.cooldown,
        )
        if sent is not None:
            save_alert_time(connection, AlertKind.TITLES_STUCK.value, sent)
    except (OSError, ConfigError, DatabaseError) as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось отправить алерт о названиях"
        )
    finally:
        connection.close()


__all__ = ["titles"]
