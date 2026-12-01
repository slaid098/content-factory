"""Alerting and crash classification for the stock top-up flow."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from content_factory.config.settings import Settings
from content_factory.db.runtime_state import load_alert_times, save_alert_time
from content_factory.schemas.config.runtime import RuntimeConfig
from content_factory.schemas.database.port import Connection
from content_factory.schemas.notify.alert import AlertKind
from content_factory.schemas.state.state import RuntimeState
from content_factory.schemas.supplier.results import ProduceResult, StopReason
from content_factory.services.notify.service import send_critical

_ZERO_RUNS_ALERT = 3
_BITBROWSER_MARKERS = ("bitbrowser", "mcp call failed")
_STORAGE_MARKERS = ("каталог", "записать", "файл запросов", "подготовить схему")


def alert_result(
    connection: Connection,
    state: RuntimeState,
    result: ProduceResult,
    settings: Settings,
    runtime: RuntimeConfig,
    now: datetime,
) -> RuntimeState:
    """Send at most one alert for the most actionable critical outcome."""
    if result.stop_reason is StopReason.CAPTCHA:
        if state.captcha_streak >= runtime.captcha.streak:
            return alert(
                connection,
                AlertKind.CAPTCHA_STREAK,
                f"капча {state.captcha_streak} раз подряд",
                state,
                settings,
                runtime,
                now,
            )
        return state

    if result.stop_reason is StopReason.NO_QUERIES:
        return alert(
            connection,
            AlertKind.NO_QUERIES,
            "нет поисковых запросов ни для одного языка",
            state,
            settings,
            runtime,
            now,
        )
    if result.stop_reason is StopReason.NO_PROGRESS:
        return alert(
            connection,
            AlertKind.ALL_DOWNLOADS_FAILED,
            "ни одного скачивания за прогон",
            state,
            settings,
            runtime,
            now,
        )
    if state.zero_runs >= _ZERO_RUNS_ALERT:
        return alert(
            connection,
            AlertKind.ZERO_PRODUCTION,
            f"{state.zero_runs} прогонов подряд без новых видео",
            state,
            settings,
            runtime,
            now,
        )
    return state


def alert(
    connection: Connection,
    kind: AlertKind,
    text: str,
    state: RuntimeState,
    settings: Settings,
    runtime: RuntimeConfig,
    now: datetime,
) -> RuntimeState:
    """Send one alert, persist its cooldown and stamp the state."""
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


def classify_crash(error: Exception) -> AlertKind:
    """Map a supplier exception to the most specific alert kind."""
    message = str(error).lower()
    if any(marker in message for marker in _BITBROWSER_MARKERS):
        return AlertKind.BITBROWSER_UNAVAILABLE
    if any(marker in message for marker in _STORAGE_MARKERS):
        return AlertKind.STORAGE_ERROR
    return AlertKind.SUPPLIER_CRASH
