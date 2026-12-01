"""Scheduled stock top-up flow."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from loguru import logger
from prefect import flow

from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import (
    Settings,
    SupplierSettings,
    get_settings,
    load_supplier_settings,
    prepare_data_dirs,
)
from content_factory.constants import (
    CONFIG_DIR,
    CONFIG_FILENAME,
    CONTENT_DIR,
    DB_DIR,
    DB_FILENAME,
)
from content_factory.db.connection import connect
from content_factory.db.runtime_state import (
    load_alert_times,
    load_state,
    save_alert_time,
    save_state,
)
from content_factory.db.supplier_gate import claim_session, finish_session, read_session
from content_factory.schemas.config.runtime import RuntimeConfig
from content_factory.schemas.database.port import Connection
from content_factory.schemas.notify.alert import AlertKind
from content_factory.schemas.state.state import RuntimeState
from content_factory.schemas.supplier.results import ProduceResult, StopReason
from content_factory.services.notify.service import send_critical
from content_factory.services.planner.service import plan_production
from content_factory.services.stock.service import count_general_stock
from content_factory.services.supplier.service import produce

_ZERO_RUNS_ALERT = 3
_BITBROWSER_MARKERS = ("bitbrowser", "mcp call failed")
_STORAGE_MARKERS = ("каталог", "записать", "файл запросов", "подготовить схему")


@dataclass(frozen=True, slots=True)
class _Prepared:
    """State needed to produce after the claim connection is closed."""

    plan: dict[str, int]
    retry: bool
    supplier_settings: SupplierSettings


@flow(name="stock_topup")
def stock_topup() -> str:
    """Выполнить один тик добора стока и вернуть код исхода."""
    settings = get_settings()
    prepare_data_dirs(settings)
    runtime = load_runtime_config(settings.data_dir / CONFIG_DIR / CONFIG_FILENAME)
    return _tick(settings, runtime, now=datetime.now(UTC))


def _tick(settings: Settings, runtime: RuntimeConfig, *, now: datetime) -> str:
    """Claim a session in a short connection, produce, then save the result."""
    prepared = _prepare(settings, runtime, now=now)
    if isinstance(prepared, str):
        return prepared

    try:
        result = produce(
            prepared.plan,
            runtime=runtime,
            settings=settings,
            supplier_settings=prepared.supplier_settings,
        )
    except Exception as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).error("Поставщик упал")
        return _save_crash(settings, runtime, prepared, ex, now)
    return _save_result(settings, runtime, prepared, result, now)


def _prepare(settings: Settings, runtime: RuntimeConfig, *, now: datetime) -> _Prepared | str:
    """Gate, plan and claim a session; the connection closes before return."""
    connection = _open(settings)
    try:
        state = load_state(connection)
        if _captcha_paused(state, now):
            logger.bind(
                outcome="captcha_pause",
                captcha_blocked_until=state.captcha_blocked_until,
            ).info("Капча ещё блокирует производство")
            return "captcha_pause"

        retry = state.captcha_streak > 0
        counts = count_general_stock(settings.data_dir / CONTENT_DIR, runtime.languages)
        plan = plan_production(counts, runtime.languages, runtime.run.batch)
        if not plan:
            logger.bind(outcome="enough_stock", counts=counts).info("Остатки на цели")
            return "enough_stock"

        supplier_settings = _supplier_settings(connection, state, settings, runtime, now)
        if isinstance(supplier_settings, str):
            return supplier_settings

        profile_id = supplier_settings.profile_id
        claimed = claim_session(
            connection,
            profile_id,
            now=now,
            interval=runtime.run.interval,
            stale_after=3 * runtime.session.duration,
        )
        if not claimed:
            session = read_session(connection, profile_id)
            logger.bind(
                outcome="session_wait",
                profile_id=profile_id,
                next_session_at=session.next_session_at if session is not None else None,
            ).info("Сессия поставщика ещё не разрешена")
            return "session_wait"

        logger.bind(plan=plan, captcha_retry=retry).info("Старт производства")
        return _Prepared(plan=plan, retry=retry, supplier_settings=supplier_settings)
    finally:
        connection.close()


def _supplier_settings(
    connection: Connection,
    state: RuntimeState,
    settings: Settings,
    runtime: RuntimeConfig,
    now: datetime,
) -> SupplierSettings | str:
    """Load supplier settings or alert and persist a terminal preparation error."""
    try:
        supplier_settings = load_supplier_settings()
    except Exception as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).error(
            "Настройки поставщика не загрузились"
        )
        state = _alert(
            connection,
            AlertKind.SUPPLIER_CRASH,
            f"настройки поставщика: {type(ex).__name__}",
            state,
            settings,
            runtime,
            now,
        )
        save_state(connection, state)
        return "supplier_error"

    if supplier_settings.profile_id.strip():
        return supplier_settings

    state = _alert(
        connection,
        AlertKind.SUPPLIER_CRASH,
        "SUPPLIER_PROFILE_ID не задан",
        state,
        settings,
        runtime,
        now,
    )
    save_state(connection, state)
    return "supplier_error"


def _save_result(
    settings: Settings,
    runtime: RuntimeConfig,
    prepared: _Prepared,
    result: ProduceResult,
    now: datetime,
) -> str:
    """Persist one produced result in a fresh connection and close the session."""
    connection = _open(settings)
    try:
        state = load_state(connection)
        state = _apply_result(state, result, runtime, now)
        state = _alert_result(connection, state, result, settings, runtime, now)
        save_state(connection, state)
        finish_session(
            connection,
            prepared.supplier_settings.profile_id,
            now=now,
            next_session_at=_next_session_at(state, runtime, now),
        )
    finally:
        connection.close()
    return _outcome(result, retry=prepared.retry)


def _save_crash(
    settings: Settings,
    runtime: RuntimeConfig,
    prepared: _Prepared,
    error: Exception,
    now: datetime,
) -> str:
    """Record a crashed session and keep the next run behind the interval."""
    connection = _open(settings)
    try:
        state = replace(load_state(connection), last_production_at=now)
        state = _alert(
            connection,
            _classify_crash(error),
            f"поставщик упал: {type(error).__name__}",
            state,
            settings,
            runtime,
            now,
        )
        save_state(connection, state)
        finish_session(
            connection,
            prepared.supplier_settings.profile_id,
            now=now,
            next_session_at=now + timedelta(seconds=runtime.run.interval),
        )
    finally:
        connection.close()
    return "supplier_error"


def _outcome(result: ProduceResult, *, retry: bool) -> str:
    """Map one non-crashing production result to the tick outcome code."""
    if result.stop_reason is StopReason.CAPTCHA:
        return "captcha"
    if result.produced_total > 0:
        return "captcha_retry" if retry else "produced"
    return "no_production"


def _next_session_at(state: RuntimeState, runtime: RuntimeConfig, now: datetime) -> datetime:
    """Return the pause until the next session, never shorter than a captcha one."""
    interval_end = now + timedelta(seconds=runtime.run.interval)
    blocked = state.captcha_blocked_until
    if blocked is not None and blocked > interval_end:
        return blocked
    return interval_end


def _open(settings: Settings) -> Connection:
    """Open the operational database for one short-lived step."""
    return connect(settings.data_dir / DB_DIR / DB_FILENAME)


def _captcha_paused(state: RuntimeState, now: datetime) -> bool:
    """Return whether the captcha pause still blocks production."""
    return state.captcha_blocked_until is not None and now < state.captcha_blocked_until


def _apply_result(
    state: RuntimeState,
    result: ProduceResult,
    runtime: RuntimeConfig,
    now: datetime,
) -> RuntimeState:
    """Fold one supplier result into the persisted state."""
    state = replace(state, last_production_at=now)
    if result.stop_reason is StopReason.CAPTCHA:
        streak = state.captcha_streak + 1
        blocked = _blocked_until(result.blocked_until, runtime.captcha.pause, now)
        if streak >= runtime.captcha.streak:
            blocked = now + timedelta(seconds=runtime.captcha.long_pause)
        return replace(state, captcha_streak=streak, captcha_blocked_until=blocked)
    zero_runs = state.zero_runs + 1 if result.produced_total == 0 else 0
    return replace(
        state,
        captcha_streak=0,
        captcha_blocked_until=None,
        zero_runs=zero_runs,
    )


def _blocked_until(value: str | None, fallback_seconds: float, now: datetime) -> datetime:
    """Parse the supplier cooldown, falling back to the configured pause."""
    if value is not None:
        parsed: datetime | None = None
        with suppress(ValueError):
            parsed = datetime.fromisoformat(value)
        if parsed is not None:
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return now + timedelta(seconds=fallback_seconds)


def _alert_result(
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
            return _alert(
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
        return _alert(
            connection,
            AlertKind.NO_QUERIES,
            "нет поисковых запросов ни для одного языка",
            state,
            settings,
            runtime,
            now,
        )
    if result.stop_reason is StopReason.NO_PROGRESS:
        return _alert(
            connection,
            AlertKind.ALL_DOWNLOADS_FAILED,
            "ни одного скачивания за прогон",
            state,
            settings,
            runtime,
            now,
        )
    if state.zero_runs >= _ZERO_RUNS_ALERT:
        return _alert(
            connection,
            AlertKind.ZERO_PRODUCTION,
            f"{state.zero_runs} прогонов подряд без новых видео",
            state,
            settings,
            runtime,
            now,
        )
    return state


def _alert(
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


def _classify_crash(error: Exception) -> AlertKind:
    """Map a supplier exception to the most specific alert kind."""
    message = str(error).lower()
    if any(marker in message for marker in _BITBROWSER_MARKERS):
        return AlertKind.BITBROWSER_UNAVAILABLE
    if any(marker in message for marker in _STORAGE_MARKERS):
        return AlertKind.STORAGE_ERROR
    return AlertKind.SUPPLIER_CRASH
