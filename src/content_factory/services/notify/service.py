"""Single entry point of best-effort critical alerts to Telegram."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from loguru import logger

from content_factory.config.settings import Settings, get_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.runtime_state import load_alert_times, save_alert_time
from content_factory.exceptions.errors import ConfigError
from content_factory.schemas.database.port import Connection
from content_factory.schemas.notify.alert import ALERT_COOLDOWN, AlertKind
from content_factory.services.notify import client


def send_alert(
    kind: AlertKind,
    text: str,
    *,
    now: datetime | None = None,
) -> datetime | None:
    """Send one alert of ``kind`` unless its cooldown is still running.

    This is the only place that checks the cooldown, writes the attempt time
    and calls Telegram. The attempt is persisted even when the transport
    fails, so a broken Telegram does not flood the operations chat on every
    tick. Without ``TELEGRAM_BOT_TOKEN`` and ``TELEGRAM_CHAT_ID`` sending is
    disabled.

    Args:
        kind: Alert kind; the cooldown is tracked separately for each kind.
        text: Alert text without secrets.
        now: Moment of the attempt; current UTC time by default.

    Returns:
        Moment of a delivered alert, or ``None`` when the alert was
        suppressed by the cooldown, Telegram is disabled, the transport failed
        or the database is unavailable.
    """
    settings = get_settings()
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        return None
    moment = now or datetime.now(UTC)
    try:
        connection = connect(settings.data_dir / DB_DIR / DB_FILENAME)
    except (OSError, ConfigError, DatabaseError) as ex:
        _log_failure(kind, ex)
        return None
    try:
        return _deliver(connection, kind, text, settings, moment)
    except (OSError, ConfigError, DatabaseError) as ex:
        _log_failure(kind, ex)
        return None
    finally:
        connection.close()


def _deliver(
    connection: Connection,
    kind: AlertKind,
    text: str,
    settings: Settings,
    moment: datetime,
) -> datetime | None:
    """Send the alert when the stored cooldown allows it and record the attempt."""
    if _in_cooldown(kind, load_alert_times(connection), moment):
        return None
    delivered = client.send_message(settings, kind, text)
    save_alert_time(connection, kind.value, moment)
    return moment if delivered else None


def _in_cooldown(
    kind: AlertKind,
    last_sent: dict[str, datetime],
    now: datetime,
) -> bool:
    """Return whether the same alert kind was sent too recently."""
    last = last_sent.get(kind.value)
    return last is not None and now - last < timedelta(seconds=ALERT_COOLDOWN)


def _log_failure(kind: AlertKind, error: Exception) -> None:
    """Log a failed database step of the alert without stopping the flow."""
    logger.bind(kind=kind.value, error=error, error_type=type(error).__name__).warning(
        "Не удалось отправить алерт {}", kind.value
    )


__all__ = ["send_alert"]
