"""Scheduled title generation flow."""

from __future__ import annotations

from loguru import logger
from prefect import flow

from content_factory.config.settings import (
    get_settings,
    load_titles_settings,
    prepare_data_dirs,
)
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import ConfigError
from content_factory.schemas.notify.alert import AlertKind
from content_factory.services.notify.service import send_alert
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
        _notify_stuck(result.stuck)
    return (
        f"titled={result.titled} skipped={result.skipped} "
        f"failed={result.failed} stuck={len(result.stuck)}"
    )


def _notify_stuck(stuck: tuple[str, ...]) -> None:
    """Send one critical alert about files stuck without a title, best effort."""
    text = f"названия не получили {len(stuck)} файлов; первый: {stuck[0]}"
    try:
        send_alert(AlertKind.TITLES_STUCK, text)
    except (OSError, ConfigError, DatabaseError) as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось отправить алерт о названиях"
        )


__all__ = ["titles"]
