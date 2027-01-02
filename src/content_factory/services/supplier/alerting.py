"""Alerts and crash classification of the supplier capsule.

Alerts are best-effort: a missing Telegram token or a transport error never
stops the tick. Delivery and the per-kind cooldown live in
:mod:`content_factory.services.notify.service`; this module only builds the
text and stamps the runtime state.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from content_factory.schemas.notify.alert import AlertKind
from content_factory.schemas.state.state import RuntimeState
from content_factory.services.notify.service import send_alert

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


def alert(kind: AlertKind, text: str, state: RuntimeState) -> RuntimeState:
    """Send one alert and stamp the state with its kind and moment.

    Args:
        kind: Alert kind; its cooldown is checked separately from other kinds.
        text: Alert text without secrets.
        state: Current runtime state.

    Returns:
        The state with the alert stamp, or the same state when the alert was
        suppressed or could not be delivered.
    """
    sent_at = send_alert(kind, text)
    if sent_at is None:
        return state
    return replace(state, last_alert_at=sent_at, last_alert_kind=kind.value)


def alert_result(
    state: RuntimeState,
    *,
    kind: AlertKind | None,
    reason: str,
    last_success_at: datetime | None,
    delta: int,
    next_run_at: datetime,
    incident_id: str | None = None,
) -> RuntimeState:
    """Send the four-part alert of a failed or paused tick.

    The text always names the project, the cause, the last success, the delta
    and the next run, so an operator can judge the tick without opening the
    logs. A stored incident adds its id to the first line.

    Args:
        state: Current runtime state.
        kind: Alert kind, or ``None`` when the failure must stay silent.
        reason: Human-readable cause of the failure.
        last_success_at: End of the latest successful tick, if any.
        delta: Change against the previous tick.
        next_run_at: Moment the next automatic tick may run.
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
    return alert(kind, text, state)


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
