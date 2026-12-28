"""Browser-only collector window: one short search session per tick.

The collector opens the profile, runs the unstarted queries of the oldest
open cycle, stores the cards and closes only its own session. It never
filters, downloads or checks frames: those steps read the queue later.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from content_factory.config.settings import (
    Settings,
    SupplierSettings,
    build_supplier_config,
)
from content_factory.constants import CONTENT_DIR, DB_DIR, DB_FILENAME, QUERIES_DIR
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.config.runtime import LanguageConfig, RuntimeConfig
from content_factory.schemas.supplier.browser import (
    BrowserSession,
    OpenedProfile,
    SessionSnapshot,
)
from content_factory.schemas.supplier.collect import (
    CollectOutcome,
    CollectResult,
    QueryOutcome,
    QueryStopReason,
)
from content_factory.schemas.supplier.runtime import CycleQuery, SupplierCycle
from content_factory.schemas.supplier.search import QuerySpec
from content_factory.schemas.supplier.settings import SupplierConfig
from content_factory.services.catalog import general_languages
from content_factory.services.incidents import record_incident
from content_factory.services.planner.service import plan_production
from content_factory.services.stock.service import count_general_stock
from content_factory.services.supplier.cycles import open_cycles
from content_factory.services.supplier.finder import open_feed, run_cycle_query
from content_factory.services.supplier.mcp import McpClient
from content_factory.services.supplier.mcp_session import McpSession
from content_factory.services.supplier.query_journal import (
    next_cycle_queries,
    record_cycle_query,
)
from content_factory.services.supplier.repository import Repository
from content_factory.services.supplier.retention import cleanup_safely

_GENERAL_NICHE = "general"


def collect_window(
    *,
    runtime: RuntimeConfig,
    settings: Settings,
    supplier_settings: SupplierSettings,
    now: datetime | None = None,
) -> CollectResult:
    """Run one short window that only searches and stores found cards.

    The daily cleanup runs before the stock check, so a full stock never
    waits for the next tick to free the database. The browser opens when an
    open cycle still has an unstarted query: a full stock prevents a new
    cycle, not the completion of the current one. A profile that is already
    open, or that another client is opening right now, is never disturbed:
    the window returns ``profile_busy`` before it opens anything. A session
    whose origin the server did not confirm as created by this call is left
    untouched.

    Args:
        runtime: Runtime limits from ``app_data/config/config.yaml``.
        settings: Service settings with the data root.
        supplier_settings: Supplier environment and profile settings.
        now: Current aware UTC moment; ``datetime.now(UTC)`` without it.

    Returns:
        Window outcome and query counters.

    Raises:
        SupplierError: The profile id is missing or the cycle journal cannot
            be read or written.
    """
    moment = now or datetime.now(UTC)
    db_path = settings.data_dir / DB_DIR / DB_FILENAME
    _cleanup(db_path, moment)
    languages = general_languages(settings.data_dir)
    counts, plan = _production_plan(runtime, settings, languages)
    cycles = open_cycles(db_path)
    planned = _cycle_queries(db_path, moment, cycles, languages)
    queries = planned[: runtime.session.queries]
    if not queries:
        return _idle_window(cycles, plan, counts)

    profile_id = supplier_settings.profile_id.strip()
    if not profile_id:
        raise SupplierError("SUPPLIER_PROFILE_ID не задан: укажите ID профиля BitBrowser")

    deadline = time.monotonic() + runtime.session.duration
    mcp = _mcp_client(supplier_settings)
    try:
        snapshot = mcp.list_sessions()
    except SupplierError as ex:
        return _unavailable(ex, profile_id)
    busy = _busy_window(snapshot, profile_id)
    if busy is not None:
        return busy

    try:
        opened = mcp.open_profile(profile_id, headless=supplier_settings.headless)
    except SupplierError as ex:
        return _unavailable(ex, profile_id)
    if _ownership_unproven(opened, profile_id):
        return CollectResult(CollectOutcome.PROFILE_BUSY)

    session = mcp.session(profile_id)
    try:
        if time.monotonic() >= deadline:
            return CollectResult(CollectOutcome.DEADLINE, skipped=len(planned))
        return _feed_window(
            session,
            queries=queries,
            planned=len(planned),
            deadline=deadline,
            runtime=runtime,
            settings=settings,
            supplier_settings=supplier_settings,
            db_path=db_path,
            profile_id=profile_id,
        )
    finally:
        _close_own_session(mcp, profile_id, opened.session_id, supplier_settings)


def _feed_window(
    session: McpSession,
    *,
    queries: list[CycleQuery],
    planned: int,
    deadline: float,
    runtime: RuntimeConfig,
    settings: Settings,
    supplier_settings: SupplierSettings,
    db_path: Path,
    profile_id: str,
) -> CollectResult:
    """Open the feed and run the window, storing evidence of a feed failure."""
    try:
        open_feed(session)
    except SupplierError as ex:
        incident_id = _record_browser_incident(
            session,
            error=ex,
            error_class="feed_unavailable",
            profile_id=profile_id,
            settings=settings,
        )
        return _unavailable(ex, profile_id, incident_id=incident_id)
    return _run_window(
        session,
        queries=queries,
        planned=planned,
        deadline=deadline,
        runtime=runtime,
        settings=settings,
        supplier_settings=supplier_settings,
        db_path=db_path,
        profile_id=profile_id,
    )


def _idle_window(
    cycles: list[SupplierCycle],
    plan: dict[str, int],
    counts: dict[str, int],
) -> CollectResult:
    """Return the outcome of a window that has no unstarted query."""
    if not cycles and not plan:
        logger.bind(outcome=CollectOutcome.ENOUGH_STOCK.value, counts=counts).info(
            "Остатки на цели, окно сборщика не открывается"
        )
        return CollectResult(CollectOutcome.ENOUGH_STOCK)
    logger.bind(outcome=CollectOutcome.NO_QUERIES.value).info(
        "В открытом цикле нет неисполненных запросов"
    )
    return CollectResult(CollectOutcome.NO_QUERIES)


def _cleanup(db_path: Path, moment: datetime) -> None:
    """Run the daily cleanup and log the deleted rows."""
    deleted = cleanup_safely(db_path, moment)
    if deleted:
        logger.bind(deleted=deleted).info("Уборка базы удалила {} строк", deleted)


def _production_plan(
    runtime: RuntimeConfig,
    settings: Settings,
    languages: Mapping[str, LanguageConfig],
) -> tuple[dict[str, int], dict[str, int]]:
    """Return the stock counts and the deficits that justify a new cycle."""
    counts = count_general_stock(settings.data_dir / CONTENT_DIR, languages)
    plan = plan_production(counts, languages, runtime.run.batch)
    return counts, plan


def _cycle_queries(
    db_path: Path,
    moment: datetime,
    cycles: list[SupplierCycle],
    languages: Mapping[str, LanguageConfig],
) -> list[CycleQuery]:
    """Return the unstarted queries of the first open cycle that still has any.

    A full stock must not block the completion of an open cycle, so the
    window is driven by ``open_cycles`` rather than by the production plan.
    Every cycle is read explicitly: a later cycle of the same language must
    not hide behind the oldest one. Languages the runtime does not serve, or
    serves disabled, are skipped.
    """
    for cycle in cycles:
        language = cycle.language
        if language is None:
            continue
        config = languages.get(language)
        if config is None or not config.enabled:
            continue
        planned = next_cycle_queries(
            db_path,
            moment,
            None,
            languages=(language,),
            cycle_id=cycle.id,
        )
        if planned:
            return planned
    return []


def _mcp_client(supplier_settings: SupplierSettings) -> McpClient:
    """Build the MCP client of the configured server."""
    return McpClient(
        supplier_settings.mcp_url.strip().rstrip("/"),
        timeout=supplier_settings.mcp_timeout,
    )


@dataclass(slots=True)
class _WindowProgress:
    """Counters and the stop state accumulated while one window runs."""

    queries_run: int = 0
    links: int = 0
    dups: int = 0
    stored: int = 0
    outcome: CollectOutcome = CollectOutcome.DONE
    failure: SupplierError | None = None
    incident_id: str | None = None


def _run_window(
    session: McpSession,
    *,
    queries: list[CycleQuery],
    planned: int,
    deadline: float,
    runtime: RuntimeConfig,
    settings: Settings,
    supplier_settings: SupplierSettings,
    db_path: Path,
    profile_id: str,
) -> CollectResult:
    """Run the planned queries and journal each one in its cycle row."""
    repo = Repository(db_path)
    configs: dict[str, SupplierConfig] = {}
    progress = _WindowProgress()
    for query in queries:
        if time.monotonic() >= deadline:
            progress.outcome = CollectOutcome.DEADLINE
            break
        cfg = _query_config_cached(
            configs, query.language, runtime, settings, supplier_settings, db_path
        )
        query_outcome = _run_query(
            cfg,
            session,
            query,
            repo,
            deadline=deadline,
            supplier_settings=supplier_settings,
            db_path=db_path,
            settings=settings,
            profile_id=profile_id,
        )
        _account_query(progress, query_outcome)
        if query_outcome.stop_reason is not QueryStopReason.DONE:
            break
        if progress.queries_run < len(queries) and time.monotonic() >= deadline:
            progress.outcome = CollectOutcome.DEADLINE
            break

    return _window_result(
        session,
        outcome=progress.outcome,
        failure=progress.failure,
        queries_run=progress.queries_run,
        planned=planned,
        links=progress.links,
        dups=progress.dups,
        stored=progress.stored,
        profile_id=profile_id,
        settings=settings,
        incident_id=progress.incident_id,
    )


def _query_config_cached(
    configs: dict[str, SupplierConfig],
    language: str,
    runtime: RuntimeConfig,
    settings: Settings,
    supplier_settings: SupplierSettings,
    db_path: Path,
) -> SupplierConfig:
    """Return the query config of a language, building it once per window."""
    cfg = configs.get(language)
    if cfg is None:
        cfg = _query_config(language, runtime, settings, supplier_settings, db_path)
        configs[language] = cfg
    return cfg


def _account_query(progress: _WindowProgress, query_outcome: QueryOutcome) -> None:
    """Add one finished query to the window counters and stop state."""
    progress.queries_run += 1
    progress.links += query_outcome.links
    progress.dups += query_outcome.dups
    progress.stored += query_outcome.stored
    if query_outcome.stop_reason is QueryStopReason.DONE:
        return
    progress.outcome = _window_outcome(query_outcome.stop_reason)
    progress.failure = query_outcome.error
    progress.incident_id = query_outcome.incident_id


def _window_result(
    session: McpSession,
    *,
    outcome: CollectOutcome,
    failure: SupplierError | None,
    queries_run: int,
    planned: int,
    links: int,
    dups: int,
    stored: int,
    profile_id: str,
    settings: Settings,
    incident_id: str | None = None,
) -> CollectResult:
    """Store the evidence of a stopped window and build its result."""
    stored_incident = (
        incident_id
        if incident_id is not None
        else _window_incident(
            session,
            outcome=outcome,
            failure=failure,
            profile_id=profile_id,
            settings=settings,
        )
    )
    return CollectResult(
        outcome=outcome,
        queries_run=queries_run,
        skipped=max(0, planned - queries_run),
        links=links,
        dups=dups,
        stored=stored,
        error=failure,
        incident_id=stored_incident,
    )


def _run_query(
    cfg: SupplierConfig,
    session: McpSession,
    query: CycleQuery,
    repo: Repository,
    *,
    deadline: float,
    supplier_settings: SupplierSettings,
    db_path: Path,
    settings: Settings,
    profile_id: str,
) -> QueryOutcome:
    """Run one cycle query, time it and write its journal row."""
    started_at = datetime.now(UTC)
    started_clock = time.monotonic()
    outcome = run_cycle_query(
        cfg,
        session,
        QuerySpec(
            query=query.query,
            language=query.language,
            source=Path(QUERIES_DIR) / f"{query.language}.txt",
        ),
        query.cycle_id,
        repo,
        deadline=deadline,
        mcp_seconds=float(supplier_settings.mcp_timeout),
    )
    browser_seconds = max(0.0, time.monotonic() - started_clock)
    if outcome.stop_reason is QueryStopReason.EXTRACTION_DRIFT:
        incident_id = _record_extraction_drift(
            session,
            query,
            outcome,
            profile_id=profile_id,
            settings=settings,
        )
        if incident_id is not None:
            outcome = replace(outcome, incident_id=incident_id)
    record_cycle_query(
        db_path,
        query,
        started_at=started_at,
        now=datetime.now(UTC),
        links=outcome.links,
        dups=outcome.dups,
        stored=outcome.stored,
        browser_seconds=browser_seconds,
        stop_reason=outcome.stop_reason.value,
    )
    _log_query_run(query, outcome, browser_seconds)
    return outcome


def _log_query_run(query: CycleQuery, outcome: QueryOutcome, browser_seconds: float) -> None:
    """Log the counters and the stop reason of one finished query."""
    logger.bind(
        cycle_id=query.cycle_id,
        query=query.query,
        stop_reason=outcome.stop_reason.value,
        links=outcome.links,
        stored=outcome.stored,
        dups=outcome.dups,
        browser_seconds=round(browser_seconds, 2),
    ).info(
        "Запрос цикла «{}» за {:.2f} с: links={}, stored={}, dup={}, причина={}",
        query.query,
        browser_seconds,
        outcome.links,
        outcome.stored,
        outcome.dups,
        outcome.stop_reason.value,
    )


def _record_extraction_drift(
    session: McpSession,
    query: CycleQuery,
    outcome: QueryOutcome,
    *,
    profile_id: str,
    settings: Settings,
) -> str | None:
    """Store the page probe, screenshot and journal keys of one drift.

    The incident is written while the browser session is still open, so the
    saved evidence describes the exact page that produced the empty
    extraction. Failure to store it must not replace the drift outcome.
    """
    evidence = outcome.evidence
    try:
        return record_incident(
            error="видимые карточки страницы не извлечены",
            error_class=QueryStopReason.EXTRACTION_DRIFT.value,
            profile_id=profile_id,
            screenshot=_page_screenshot(session),
            url=evidence.url if evidence is not None else _page_url(session),
            title=evidence.title if evidence is not None else _page_title(session),
            metadata={
                "query": query.query,
                "language": query.language,
                "visible_cards": 0 if evidence is None else evidence.visible_cards,
                "extracted_cards": 0 if evidence is None else evidence.extracted_cards,
            },
            probe=None if evidence is None else evidence.probe,
            query_id=query.query_id,
            cycle_id=query.cycle_id,
            settings=settings,
        )
    except Exception as ex:
        logger.bind(error_type=type(ex).__name__).warning(
            "Не удалось записать инцидент расхождения извлечения: {}", ex
        )
        return None


def _query_config(
    language: str,
    runtime: RuntimeConfig,
    settings: Settings,
    supplier_settings: SupplierSettings,
    db_path: Path,
) -> SupplierConfig:
    """Build the finder config of one query language."""
    return build_supplier_config(
        supplier_settings,
        runtime,
        db_path=db_path,
        content_dir=settings.data_dir / CONTENT_DIR / _GENERAL_NICHE / language,
        language=language,
    )


def _window_outcome(reason: QueryStopReason) -> CollectOutcome:
    """Map a stopped query to the outcome of the whole window."""
    if reason is QueryStopReason.CAPTCHA:
        return CollectOutcome.CAPTCHA
    if reason is QueryStopReason.DEADLINE:
        return CollectOutcome.DEADLINE
    if reason is QueryStopReason.EXTRACTION_DRIFT:
        return CollectOutcome.EXTRACTION_DRIFT
    return CollectOutcome.MCP_UNAVAILABLE


def _unavailable(
    ex: SupplierError,
    profile_id: str,
    *,
    incident_id: str | None = None,
) -> CollectResult:
    """Keep the original failure so the flow can classify it.

    A network error, an HTTP 429/5xx or a timeout must retry on the next tick
    without a pause, while a real MCP outage and an unavailable search have
    their own pauses. Turning every failure into a synthetic MCP error here
    would hide those differences from the failure policy. ``incident_id``
    names the stored evidence of the same failure, when it was written.
    """
    logger.bind(
        error=ex,
        error_type=type(ex).__name__,
        profile_id=profile_id,
        incident_id=incident_id,
        outcome=CollectOutcome.MCP_UNAVAILABLE.value,
    ).warning("Вызов MCP прервал окно сборщика")
    return CollectResult(CollectOutcome.MCP_UNAVAILABLE, error=ex, incident_id=incident_id)


def _busy_window(snapshot: SessionSnapshot, profile_id: str) -> CollectResult | None:
    """Return a busy result when the profile is open or being opened."""
    active = _active_session(snapshot, profile_id)
    if active is None and not snapshot.pending_opens:
        return None
    logger.bind(
        outcome=CollectOutcome.PROFILE_BUSY.value,
        profile_id=profile_id,
        active_session=None if active is None else active.session_id,
        idle_seconds=None if active is None else active.idle_seconds,
        pending_opens=snapshot.pending_opens,
    ).info("Профиль занят или открывается, окно сборщика не запускается")
    return CollectResult(CollectOutcome.PROFILE_BUSY)


def _ownership_unproven(opened: OpenedProfile, profile_id: str) -> bool:
    """Return whether the server failed to prove that this call created the session."""
    if opened.created is True:
        return False
    logger.bind(
        outcome=CollectOutcome.PROFILE_BUSY.value,
        profile_id=profile_id,
        session_id=opened.session_id,
        created=opened.created,
    ).warning("Сервер не подтвердил, что сессия создана этим окном: чужую сессию не трогаю")
    return True


def _active_session(snapshot: SessionSnapshot, profile_id: str) -> BrowserSession | None:
    """Return the session of ``profile_id`` from a snapshot, if any."""
    return next((item for item in snapshot.sessions if item.profile_id == profile_id), None)


def _window_incident(
    session: McpSession,
    *,
    outcome: CollectOutcome,
    failure: SupplierError | None,
    profile_id: str,
    settings: Settings,
) -> str | None:
    """Store the evidence of a browser failure that stopped the window."""
    error_class = _incident_class(outcome, failure)
    if error_class is None:
        return None
    error: BaseException | str = failure if failure is not None else "captcha"
    return _record_browser_incident(
        session,
        error=error,
        error_class=error_class,
        profile_id=profile_id,
        settings=settings,
    )


def _incident_class(outcome: CollectOutcome, failure: SupplierError | None) -> str | None:
    """Map the stopped window to its incident class, or ``None``."""
    if outcome is CollectOutcome.CAPTCHA:
        return "captcha"
    if outcome is CollectOutcome.MCP_UNAVAILABLE and failure is not None:
        if "поиск недоступен" in str(failure).lower():
            return "search_unavailable"
        return "browser_error"
    return None


def _record_browser_incident(
    session: McpSession,
    *,
    error: BaseException | str,
    error_class: str,
    profile_id: str,
    settings: Settings,
) -> str | None:
    """Collect page facts and store one incident before the session closes.

    Every evidence operation is best-effort: a failed screenshot or page
    fact must not change the outcome of the window and must not prevent the
    profile from being closed. Storage itself is wrapped once more so even a
    broken capsule cannot replace the original browser error.
    """
    screenshot = _page_screenshot(session)
    url = _page_url(session)
    title = _page_title(session)
    try:
        return record_incident(
            error=error,
            error_class=error_class,
            profile_id=profile_id,
            screenshot=screenshot,
            url=url,
            title=title,
            settings=settings,
        )
    except Exception as ex:
        logger.bind(error_type=type(ex).__name__).warning(
            "Не удалось записать инцидент браузера: {}", ex
        )
        return None


def _page_screenshot(session: McpSession) -> bytes | None:
    """Take a screenshot without letting a failure escape."""
    try:
        return session.screenshot()
    except Exception as ex:
        logger.bind(error_type=type(ex).__name__).warning(
            "Не удалось снять скриншот для инцидента: {}", ex
        )
        return None


def _page_url(session: McpSession) -> str | None:
    """Read the current URL without letting a failure escape."""
    try:
        return session.url()
    except Exception as ex:
        logger.bind(error_type=type(ex).__name__).warning(
            "Не удалось прочитать URL для инцидента: {}", ex
        )
        return None


def _page_title(session: McpSession) -> str | None:
    """Read the page title without letting a failure escape."""
    try:
        return session.title()
    except Exception as ex:
        logger.bind(error_type=type(ex).__name__).warning(
            "Не удалось прочитать заголовок для инцидента: {}", ex
        )
        return None


def _close_own_session(
    mcp: McpClient,
    profile_id: str,
    session_id: str,
    supplier_settings: SupplierSettings,
) -> None:
    """Close the profile only while its active session is the one we opened.

    The session was created by this window, but the server may have handed
    the profile to another client since. The active session is checked once
    more, and a pending open or a different id leaves the profile untouched.
    """
    if not supplier_settings.close_profile_after_crawl:
        return
    try:
        snapshot = mcp.list_sessions()
    except SupplierError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__, profile_id=profile_id).warning(
            "Не удалось проверить сессию перед закрытием профиля"
        )
        return
    if snapshot.pending_opens:
        logger.bind(
            profile_id=profile_id,
            pending_opens=snapshot.pending_opens,
        ).warning("Другой клиент открывает профиль: не закрываю")
        return
    active = _active_session(snapshot, profile_id)
    if active is None:
        return
    if active.session_id != session_id:
        logger.bind(
            profile_id=profile_id,
            expected=session_id,
            active=active.session_id,
            idle_seconds=active.idle_seconds,
            last_activity=active.last_activity,
        ).warning("Сессия профиля сменилась: чужую сессию не закрываю")
        return
    try:
        mcp.close_profile(profile_id)
    except SupplierError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось закрыть профиль BitBrowser"
        )
        return
    logger.bind(
        profile_id=profile_id,
        session_id=session_id,
        idle_seconds=active.idle_seconds,
    ).info("Профиль закрыт после окна сборщика")


__all__ = ["collect_window"]
