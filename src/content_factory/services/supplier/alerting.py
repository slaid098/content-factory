"""Alerts and crash classification of the supplier capsule.

Alerts are best-effort: a missing Telegram token or a transport error never
stops the tick. The cooldown is stored per alert kind, so a repeated failure
does not flood the operations chat.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from content_factory.config.settings import Settings
from content_factory.db.runtime_state import load_alert_times, save_alert_time
from content_factory.schemas.config.runtime import RuntimeConfig
from content_factory.schemas.database.port import Connection
from content_factory.schemas.notify.alert import AlertKind
from content_factory.schemas.state.state import RuntimeState
from content_factory.services.notify.service import send_critical

_BITBROWSER_MARKERS = ("bitbrowser", "mcp call failed")
_STORAGE_MARKERS = (
    "каталог",
    "записать",
    "файл запросов",
    "подготовить схему",
    "диск полон",
    "no space",
    "disk full",
    "permission denied",
    "нет прав",
    "read-only",
)


def alert(
    connection: Connection,
    kind: AlertKind,
    text: str,
    state: RuntimeState,
    settings: Settings,
    runtime: RuntimeConfig,
    now: datetime,
) -> RuntimeState:
    """Send one alert, persist its cooldown and stamp the state.

    Args:
        connection: Open connection to the operational database.
        kind: Alert kind; its cooldown is checked separately from other kinds.
        text: Alert text without secrets.
        state: Current runtime state.
        settings: Settings with the bot token and the target chat.
        runtime: Runtime limits with the alert cooldown.
        now: Current aware UTC time.

    Returns:
        The state with the alert stamp, or the same state when the alert was
        suppressed or could not be delivered.
    """
    sent_at = send_critical(
        kind,
        text,
        settings=settings,
        last_sent=load_alert_times(connection),
        cooldown=runtime.alerts.cooldown,
        now=now,
    )
    if sent_at is None:
        return state
    save_alert_time(connection, kind.value, sent_at)
    return replace(state, last_alert_at=sent_at, last_alert_kind=kind.value)


def alert_result(
    connection: Connection,
    state: RuntimeState,
    *,
    kind: AlertKind | None,
    reason: str,
    last_success_at: datetime | None,
    delta: int,
    next_run_at: datetime,
    settings: Settings,
    runtime: RuntimeConfig,
    now: datetime,
    incident_id: str | None = None,
) -> RuntimeState:
    """Send the four-part alert of a failed or paused tick.

    The text always names the project, the cause, the last success, the delta
    and the next run, so an operator can judge the tick without opening the
    logs. A stored incident adds its id to the first line.

    Args:
        connection: Open connection to the operational database.
        state: Current runtime state.
        kind: Alert kind, or ``None`` when the failure must stay silent.
        reason: Human-readable cause of the failure.
        last_success_at: End of the latest successful tick, if any.
        delta: Change against the previous tick.
        next_run_at: Moment the next automatic tick may run.
        settings: Settings with the bot token and the target chat.
        runtime: Runtime limits with the alert cooldown.
        now: Current aware UTC time.
        incident_id: Stored incident of the same failure, if one was written.

    Returns:
        The state with the alert stamp, or the same state when there was
        nothing to send.
    """
    if kind is None:
        return state
    header = "Content Factory"
    if incident_id is not None:
        header = f"{header} · инцидент {incident_id}"
    last_success = last_success_at.isoformat() if last_success_at is not None else "нет"
    text = (
        f"{header}\n"
        f"причина: {reason}\n"
        f"последний успех: {last_success}\n"
        f"дельта: {delta:+d}\n"
        f"следующий запуск: {next_run_at.isoformat()}"
    )
    return alert(connection, kind, text, state, settings, runtime, now)


def classify_crash(error: Exception) -> AlertKind:
    """Map a supplier exception to the most specific alert kind.

    Args:
        error: Exception caught by the flow.

    Returns:
        BitBrowser, storage or generic supplier crash kind.
    """
    message = str(error).lower()
    if any(marker in message for marker in _BITBROWSER_MARKERS):
        return AlertKind.BITBROWSER_UNAVAILABLE
    if any(marker in message for marker in _STORAGE_MARKERS):
        return AlertKind.STORAGE_ERROR
    return AlertKind.SUPPLIER_CRASH


__all__ = ["alert", "alert_result", "classify_crash"]
