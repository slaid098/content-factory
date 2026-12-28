"""One tick of the independent query flow: close, analyse and open a cycle.

The tick is a retry, not a loop: it closes the cycles that finished, analyses
at most one closed cycle in the same transaction that stamps it, and opens a
new cycle only while no previous one is open. A series of three closed cycles
without a downloaded video pauses the collector and the query step instead of
spending more browser time; the pause lives in ``flow_state`` and the flow
ends, so nothing sleeps inside the tick.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from loguru import logger

from content_factory.config.settings import QueryGeneratorSettings, Settings
from content_factory.constants import CONTENT_DIR, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.runtime_state import load_state, save_state
from content_factory.db.supplier_flow_state import pause_flow, read_flow_state
from content_factory.schemas.config.runtime import RuntimeConfig
from content_factory.schemas.notify.alert import AlertKind
from content_factory.schemas.supplier.policy import FailureAction
from content_factory.schemas.supplier.runtime import CycleFunnel, FlowState
from content_factory.schemas.supplier.tick import QueriesOutcome, QueriesTickResult
from content_factory.services.catalog import general_languages
from content_factory.services.planner.service import plan_production
from content_factory.services.stock.service import count_general_stock
from content_factory.services.supplier.alerting import alert_result
from content_factory.services.supplier.cycles import (
    close_cycle,
    cycle_history,
    expired_cycles,
    open_cycle,
    open_cycles,
    ready_cycles,
    zero_streak,
)
from content_factory.services.supplier.query_journal import (
    analyse_next_cycle,
    apply_query_policy,
    cycle_stats,
    recent_queries,
    select_survivors,
)
from content_factory.services.supplier.query_state import CYCLE_KEEP
from content_factory.services.supplier.querygen import generate_cycle_queries, validate_queries

_FLOW = "queries"
_COLLECT_FLOW = "collect"
_STREAK_LIMIT = 3
_HISTORY_LIMIT = 20
_PAUSE_HOURS = 24
_CYCLE_BATCH = 10
_RECENT_LIMIT = 50


def run_queries_tick(
    *,
    runtime: RuntimeConfig,
    settings: Settings,
    query_settings: QueryGeneratorSettings,
    now: datetime | None = None,
) -> QueriesTickResult:
    """Run the ordered steps of one query planning tick.

    Args:
        runtime: Runtime limits from ``app_data/config/config.yaml``.
        settings: Service settings with the data root and the alert chat.
        query_settings: Query generator settings from ``QUERIES_*``.
        now: Current aware UTC moment; ``datetime.now(UTC)`` without it.

    Returns:
        Outcome code, opened cycle and the model analysis, if any.

    Raises:
        SupplierError: The cycle journal cannot be read or written.
        LlmError: The model is unavailable; the current cycle is untouched and
            the next tick retries.
    """
    moment = now or datetime.now(UTC)
    db_path = settings.data_dir / DB_DIR / DB_FILENAME
    state = _read_state(db_path)
    paused_until = None if state is None else state.paused_until
    if paused_until is not None and moment < paused_until:
        logger.bind(outcome=QueriesOutcome.PAUSED.value, paused_until=paused_until).info(
            "Шаг запросов на паузе до {}",
            paused_until,
        )
        return QueriesTickResult(QueriesOutcome.PAUSED)

    _close_ready(db_path, moment)
    _close_expired(db_path, moment, state)
    funnel = analyse_next_cycle(
        db_path,
        moment,
        cooldown_days=query_settings.cooldown_days,
    )
    if funnel is not None:
        _log_funnel(funnel)

    languages = general_languages(settings.data_dir)
    counts = count_general_stock(settings.data_dir / CONTENT_DIR, languages)
    plan = plan_production(counts, languages, runtime.run.batch)
    if not plan:
        logger.bind(outcome=QueriesOutcome.ENOUGH_STOCK.value, counts=counts).info(
            "Остатки на цели, цикл запросов не открывается"
        )
        return QueriesTickResult(QueriesOutcome.ENOUGH_STOCK)

    history = cycle_history(db_path, _HISTORY_LIMIT)
    fresh = _since_pause(history, state)
    drift_cycles = [item for item in fresh if item.drifts > 0]
    if drift_cycles:
        logger.bind(
            cycles=[item.cycle_id for item in drift_cycles],
            drifts=sum(item.drifts for item in drift_cycles),
            outcome=QueriesOutcome.CYCLE_OPEN.value,
        ).warning("Циклы с extraction_drift не считаются пустой выдачей и не запускают паузу")
    if zero_streak(fresh, _STREAK_LIMIT) >= _STREAK_LIMIT:
        return _zero_pause(db_path, settings, runtime, history, moment)
    open_languages = {
        cycle.language for cycle in open_cycles(db_path) if cycle.language is not None
    }
    targets = [language for language in plan if language not in open_languages]
    if not targets:
        logger.bind(
            outcome=QueriesOutcome.CYCLE_OPEN.value,
            languages=sorted(open_languages),
        ).info("У каждого языка с дефицитом уже открыт цикл, новые запросы не генерируются")
        return QueriesTickResult(QueriesOutcome.CYCLE_OPEN)

    language = targets[0]
    return _open_next_cycle(db_path, language, runtime, settings, query_settings, moment)


def _read_state(db_path: Path) -> FlowState | None:
    """Read the stored pause of the query step."""
    connection = connect(db_path)
    try:
        return read_flow_state(connection, _FLOW)
    finally:
        connection.close()


def _close_ready(db_path: Path, now: datetime) -> None:
    """Close every cycle whose queries and videos reached a terminal state."""
    for cycle in ready_cycles(db_path):
        if close_cycle(db_path, cycle.id, now=now):
            logger.bind(cycle_id=cycle.id, language=cycle.language).info(
                "Цикл {} закрыт: все запросы исполнены, все видео в терминальном статусе",
                cycle.id,
            )


def _close_expired(db_path: Path, now: datetime, state: FlowState | None) -> None:
    """Close cycles older than the fuse and reject their leftover cards."""
    pause_start = state.updated_at if state is not None and state.paused_until else None
    pause_end = state.paused_until if state is not None else None
    for cycle in expired_cycles(db_path, now, pause_start=pause_start, pause_end=pause_end):
        if close_cycle(db_path, cycle.id, now=now, reject_reason="cycle_timeout"):
            logger.bind(cycle_id=cycle.id, language=cycle.language, reason="cycle_timeout").warning(
                "Цикл {} открыт дольше суток: остаток видео отклонён по cycle_timeout",
                cycle.id,
            )


def _since_pause(history: list[CycleFunnel], state: FlowState | None) -> list[CycleFunnel]:
    """Drop cycles closed before the last stored pause.

    The cycles that triggered a zero-production pause must not trigger it
    again as soon as the pause ends: only new cycles count towards the next
    streak.
    """
    if state is None or state.pause_reason is None:
        return history
    return [
        item for item in history if item.closed_at is not None and item.closed_at > state.updated_at
    ]


def _zero_pause(
    db_path: Path,
    settings: Settings,
    runtime: RuntimeConfig,
    history: list[CycleFunnel],
    now: datetime,
) -> QueriesTickResult:
    """Pause the collector and the query step after three empty cycles."""
    until = now + timedelta(hours=_PAUSE_HOURS)
    action = FailureAction(
        pause_seconds=_PAUSE_HOURS * 60 * 60,
        alert=AlertKind.ZERO_PRODUCTION,
        reason="три закрытых цикла подряд без скачанных видео",
    )
    _pause(db_path, until=until, reason=action.reason, now=now)
    _notify(
        db_path,
        settings,
        runtime,
        action,
        history=history,
        next_run_at=until,
        now=now,
    )
    logger.bind(outcome=QueriesOutcome.ZERO_PAUSE.value, paused_until=until).warning(
        "Три закрытых цикла подряд без скачиваний: пауза до {}",
        until,
    )
    return QueriesTickResult(QueriesOutcome.ZERO_PAUSE)


def _notify(
    db_path: Path,
    settings: Settings,
    runtime: RuntimeConfig,
    action: FailureAction,
    *,
    history: list[CycleFunnel],
    next_run_at: datetime,
    now: datetime,
) -> None:
    """Send the four-part alert of a paused or empty query step."""
    latest = history[0] if history else None
    previous = history[1] if len(history) > 1 else None
    success = next((item for item in history if item.downloaded > 0), None)
    delta = (latest.downloaded if latest is not None else 0) - (
        previous.downloaded if previous is not None else 0
    )
    last_success = success.closed_at if success is not None else None
    connection = connect(db_path)
    try:
        state = load_state(connection)
        if last_success is None:
            stored = read_flow_state(connection, _FLOW)
            last_success = None if stored is None else stored.last_success_at
        if action.alert is None:
            return
        state = alert_result(
            connection,
            state,
            kind=action.alert,
            reason=action.reason,
            last_success_at=last_success,
            delta=delta,
            next_run_at=next_run_at,
            settings=settings,
            runtime=runtime,
            now=now,
        )
        save_state(connection, state)
    finally:
        connection.close()


def _pause(db_path: Path, *, until: datetime, reason: str, now: datetime) -> None:
    """Store the pause of both steps that spend browser time."""
    connection = connect(db_path)
    try:
        for flow in (_COLLECT_FLOW, _FLOW):
            pause_flow(connection, flow, until=until, reason=reason, now=now)
    finally:
        connection.close()


def _open_next_cycle(
    db_path: Path,
    language: str,
    runtime: RuntimeConfig,
    service_settings: Settings,
    settings: QueryGeneratorSettings,
    now: datetime,
) -> QueriesTickResult:
    """Rank the journal, top it up from the model and open the next cycle."""
    queries, starter, analysis, selected = _plan_queries(
        db_path,
        language,
        settings,
        now,
    )
    if not queries:
        return _no_queries(db_path, service_settings, runtime, language, now)
    cycle_id = open_cycle(db_path, language, queries, now=now)
    outcome = QueriesOutcome.STARTED if starter else QueriesOutcome.OPENED
    logger.bind(
        outcome=outcome.value,
        language=language,
        cycle_id=cycle_id,
        queries=len(queries),
        generated=len(queries) - selected,
        ranked=selected,
    ).info("Открыт цикл {} для {}: {} запросов", cycle_id, language, len(queries))
    return QueriesTickResult(
        outcome,
        language=language,
        queries=len(queries),
        cycle_id=cycle_id,
        analysis=analysis,
    )


def _plan_queries(
    db_path: Path,
    language: str,
    settings: QueryGeneratorSettings,
    now: datetime,
) -> tuple[list[str], bool, str, int]:
    """Build the next batch from the ranked journal and the model."""
    apply_query_policy(
        db_path,
        language,
        now,
        cooldown_days=settings.cooldown_days,
    )
    stats = cycle_stats(db_path, language)
    recent = recent_queries(db_path, language, _RECENT_LIMIT)
    starter = not stats
    selected = select_survivors(stats, CYCLE_KEEP)
    count = _CYCLE_BATCH - len(selected)
    analysis = ""
    accepted: list[str] = []
    if count > 0:
        generated = generate_cycle_queries(
            language,
            count,
            recent,
            stats,
            settings,
            starter=starter,
        )
        accepted = validate_queries(language, generated.queries, recent, settings)[:count]
        analysis = generated.analysis
        if analysis:
            logger.bind(language=language, analysis=analysis).info(
                "Анализ модели по воронке запросов: {}", analysis
            )
    return _merge(selected, accepted), starter, analysis, len(selected)


def _no_queries(
    db_path: Path,
    settings: Settings,
    runtime: RuntimeConfig,
    language: str,
    now: datetime,
) -> QueriesTickResult:
    """Alert that the model produced no query and keep the step unpaused."""
    action = FailureAction(
        pause_seconds=0.0,
        alert=AlertKind.NO_QUERIES,
        reason="модель не дала ни одного валидного запроса",
    )
    _notify(
        db_path,
        settings,
        runtime,
        action,
        history=[],
        next_run_at=now + timedelta(seconds=runtime.run.interval),
        now=now,
    )
    logger.bind(outcome=QueriesOutcome.NO_QUERIES.value, language=language).warning(
        "Нет валидных запросов для {}, цикл не открыт",
        language,
    )
    return QueriesTickResult(QueriesOutcome.NO_QUERIES, language=language)


def _merge(selected: list[str], accepted: list[str]) -> list[str]:
    """Merge ranked and generated queries without case-insensitive repeats."""
    seen: set[str] = set()
    result: list[str] = []
    for query in [*selected, *accepted]:
        key = query.casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(query)
    return result


def _log_funnel(funnel: CycleFunnel) -> None:
    """Log the analysed funnel with its counters."""
    logger.bind(
        cycle_id=funnel.cycle_id,
        language=funnel.language,
        queries=funnel.queries,
        executed=funnel.executed,
        drifts=funnel.drifts,
        links=funnel.links,
        dups=funnel.dups,
        stored=funnel.stored,
        found=funnel.found,
        approved=funnel.approved,
        downloaded=funnel.downloaded,
        browser_seconds=round(funnel.browser_seconds, 2),
    ).info("Воронка цикла {}: {}", funnel.cycle_id, funnel.downloaded)


__all__ = ["run_queries_tick"]
