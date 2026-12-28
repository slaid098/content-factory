"""Поиск видео TikTok в ленте через действия BitBrowser MCP."""

from __future__ import annotations

import random
import re
import time
from collections.abc import Callable

from loguru import logger

from content_factory.config.settings import ClassifierSettings, load_classifier_settings
from content_factory.exceptions.errors import ConfigError, SupplierError
from content_factory.schemas.supplier.captcha import CaptchaKind, CaptchaVerdict
from content_factory.schemas.supplier.collect import ExtractionDrift, QueryOutcome, QueryStopReason
from content_factory.schemas.supplier.ports import CollectedSink
from content_factory.schemas.supplier.progress import QueryStats
from content_factory.schemas.supplier.search import QuerySpec, SearchCard
from content_factory.schemas.supplier.search_probe import SearchProbe
from content_factory.schemas.supplier.settings import SupplierConfig
from content_factory.schemas.supplier.video import Video
from content_factory.services.supplier.captcha import (
    classify_page,
)
from content_factory.services.supplier.captcha import (
    looks_like_captcha_text as _looks_like_captcha_text,
)
from content_factory.services.supplier.captcha import (
    looks_like_captcha_url as _looks_like_captcha_url,
)
from content_factory.services.supplier.mcp_session import McpSession
from content_factory.services.supplier.search_probe import (
    extract_search_cards,
    normalize_url,
    parse_dom_cards,
    probe_search_page,
    visible_content_count,
)

_HOME_URL = "https://www.tiktok.com/"
_SEARCH_BOX_SELECTOR = '[role="searchbox"]'
# Свёрнутая шапка держит input[name="q"] в DOM, но он не виден. Ждём и печатаем
# ровно в видимое поле: невидимое не должно считаться найденным.
_SEARCH_INPUT_SELECTOR = 'input[name="q"]:visible'
_SEARCH_FIELD_ATTEMPTS = 3
_SEARCH_BOX_WAIT_MS = 10_000
_SEARCH_INPUT_WAIT_MS = 10_000
# Проба читает страницу сама: CSS-селектор карточки больше не источник истины.
# Опрос идёт фиксированное число раз, чтобы зависший MCP не держал запрос.
_CARD_WAIT_ATTEMPTS = 20
_CARD_POLL_SECONDS = 1.0
_NO_MORE_MARKERS = ("результатов больше нет", "no more results")
_HUMAN_IDLE_CHUNK_MIN = 8.0
_HUMAN_IDLE_CHUNK_MAX = 14.0

_VIDEO_URL_RE = re.compile(r"https?://(?:www\.)?tiktok\.com/@([^/?#]+)/video/(\d+)")


class _CaptchaDetected(Exception):
    """Internal signal: TikTok asked for human verification."""

    def __init__(self, stats: QueryStats) -> None:
        super().__init__("captcha")
        self.stats = stats


class _DeadlineReached(Exception):
    """Internal signal: the window leaves no time for one MCP call."""

    def __init__(self, stats: QueryStats) -> None:
        super().__init__("deadline")
        self.stats = stats


class _ExtractionDrift(Exception):
    """Internal signal: the page shows content cards the query cannot extract."""

    def __init__(self, stats: QueryStats, probe: SearchProbe) -> None:
        super().__init__("extraction_drift")
        self.stats = stats
        self.probe = probe


_StoreFound = Callable[[Video], bool]


def parse_search_dom(dom: str) -> list[SearchCard]:
    """Разобрать карточки выдачи TikTok из упрощённого DOM.

    Карточка определяется по продуктовому URL ``/@author/video/<id>`` или
    ``/@author/photo/<id>``. Старая разметка ``AVideoContainer`` и
    ``video-count`` остаётся совместимой, но не обязательна.

    Args:
        dom: Упрощённый DOM, который вернуло действие MCP ``dom``.

    Returns:
        Карточки в порядке DOM.
    """
    return parse_dom_cards(dom)


def _normalize_url(url: str) -> str:
    return normalize_url(url)


def _remember_error(stats: QueryStats, error: SupplierError) -> None:
    """Keep the first real failure behind the error counter.

    The counter alone loses the exception, and the flow then invents an MCP
    outage that pauses every collector for fifteen minutes. The caller owns
    the counter; this helper only remembers the first exception it saw.
    """
    if stats.error is None:
        stats.error = error


def parse_video_url(url: str) -> tuple[str, str] | None:
    """Вернуть ``(author, video_id)`` из ссылки на видео TikTok."""
    match = _VIDEO_URL_RE.search(url.strip())
    if match is None:
        return None
    return match.group(1), match.group(2)


def _current_url(session: McpSession) -> str:
    try:
        return session.url()
    except SupplierError:
        return ""


def _is_captcha_page(session: McpSession) -> bool:
    if _looks_like_captcha_url(_current_url(session)):
        return True
    dom = session.get_dom(
        max_depth=10,
        max_children=50,
        max_output_chars=30_000,
        text_max_length=200,
    )
    return _looks_like_captcha_text(dom)


def _load_classifier_settings() -> ClassifierSettings | None:
    """Read the classifier settings once and keep a broken environment non-fatal."""
    try:
        return load_classifier_settings()
    except ConfigError as ex:
        logger.bind(error_type=type(ex).__name__).warning(
            "Настройки классификатора страницы недоступны: {}", ex
        )
        return None


def _classify_page_after_timeout(
    session: McpSession,
    settings: ClassifierSettings | None,
) -> CaptchaVerdict:
    """Classify the page after the card wait failed; never raises."""
    if settings is None:
        logger.bind(
            kind=CaptchaKind.UNAVAILABLE.value,
            score=0.0,
            reason="classifier_settings_unavailable",
        ).warning(
            "Классификатор страницы недоступен: kind=unavailable, score=0.0, "
            "reason=classifier_settings_unavailable"
        )
        return CaptchaVerdict(CaptchaKind.UNAVAILABLE, 0.0)
    url = _current_url(session)
    try:
        dom = session.get_dom(
            max_depth=10,
            max_children=50,
            max_output_chars=30_000,
            text_max_length=200,
        )
    except SupplierError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось прочитать DOM для классификации страницы"
        )
        dom = ""
    try:
        png = session.screenshot()
    except SupplierError as ex:
        logger.bind(
            error=ex,
            error_type=type(ex).__name__,
            kind=CaptchaKind.UNAVAILABLE.value,
            score=0.0,
            reason="screenshot_error",
        ).warning(
            "Не удалось снять скриншот страницы для классификации: "
            "kind=unavailable, score=0.0, reason=screenshot_error"
        )
        return CaptchaVerdict(CaptchaKind.UNAVAILABLE, 0.0)
    verdict = classify_page(url, dom, png, settings)
    logger.bind(
        kind=verdict.kind.value,
        score=verdict.score,
        reason="card_timeout",
        url=url,
    ).info(
        "Классификация страницы после ожидания карточек: kind={}, score={}, reason=card_timeout",
        verdict.kind.value,
        verdict.score,
    )
    return verdict


def _sleep_human(session: McpSession, seconds: float) -> None:
    remaining = max(0.0, seconds)
    while remaining > 0:
        chunk = min(remaining, random.uniform(_HUMAN_IDLE_CHUNK_MIN, _HUMAN_IDLE_CHUNK_MAX))
        try:
            session.human_idle(max(1, int(chunk * 1000)))
        except SupplierError:
            time.sleep(chunk)
        remaining -= chunk


def _pause(
    session: McpSession,
    minimum: float,
    maximum: float,
) -> None:
    _sleep_human(session, random.uniform(minimum, maximum))


def _resolve_ref(session: McpSession, ref: str) -> str | None:
    value = session.get_attribute("href", ref=ref)
    if not value:
        return None
    return _normalize_url(value)


def _store_card(
    card: SearchCard,
    spec: QuerySpec,
    cfg: SupplierConfig,
    session: McpSession,
    seen: set[str],
    store: _StoreFound,
    stats: QueryStats,
) -> str:
    full_url = card.href_prefix
    if "..." in full_url or "…" in full_url:
        try:
            full_url = _resolve_ref(session, card.ref) or ""
        except SupplierError as ex:
            _remember_error(stats, ex)
            logger.bind(error=ex, error_type=type(ex).__name__, query=spec.query).warning(
                "Не удалось прочитать ссылку карточки по запросу «{}»", spec.query
            )
            return "error"
    parsed = parse_video_url(full_url or "")
    if parsed is None:
        return "error"

    author, video_id = parsed
    if video_id in seen:
        return "duplicate"
    seen.add(video_id)

    video = Video(
        video_id=video_id,
        url=f"https://www.tiktok.com/@{author}/video/{video_id}",
        author=author,
        query=spec.query,
        language=cfg.language,
    )
    try:
        inserted = store(video)
    except SupplierError as ex:
        _remember_error(stats, ex)
        logger.bind(error=ex, error_type=type(ex).__name__, video_id=video_id).error(
            "Не удалось сохранить видео {}", video_id
        )
        return "error"
    return "found" if inserted else "duplicate"


def _open_search_field(session: McpSession, spec: QuerySpec) -> bool:
    """Открыть поле поиска кликом по строке, если оно ещё не открыто.

    Кнопка поиска может ещё не отрисоваться, а одиночный клик — упасть на
    коротком сбое MCP. Поэтому кнопка ожидается, клик повторяется, а поле
    проверяется после каждой попытки: повтор не должен стоить часовой паузы.

    Args:
        session: Page session of an open BitBrowser profile.
        spec: Query to type into the search box.

    Returns:
        ``True`` when the input field is visible.

    Raises:
        SupplierError: The field did not open after every attempt; the text
            keeps the last MCP reason for the failure policy.
    """
    if _search_input_ready(session, timeout_ms=2_000):
        return True

    last_error: SupplierError | None = None
    for attempt in range(1, _SEARCH_FIELD_ATTEMPTS + 1):
        try:
            session.wait_for_selector(_SEARCH_BOX_SELECTOR, timeout_ms=_SEARCH_BOX_WAIT_MS)
            session.click(selector=_SEARCH_BOX_SELECTOR)
        except SupplierError as ex:
            last_error = ex
            logger.bind(
                error=ex,
                error_type=type(ex).__name__,
                query=spec.query,
                attempt=attempt,
            ).warning(
                "Попытка {} открыть поле поиска не удалась по запросу «{}»: {}",
                attempt,
                spec.query,
                ex,
            )
        if _search_input_ready(session, timeout_ms=_SEARCH_INPUT_WAIT_MS):
            return True
        logger.bind(query=spec.query, attempt=attempt).warning(
            "Поле поиска не появилось после попытки {} по запросу «{}»",
            attempt,
            spec.query,
        )

    detail = f": {last_error}" if last_error is not None else ""
    logger.bind(
        query=spec.query,
        attempts=_SEARCH_FIELD_ATTEMPTS,
        error=last_error,
    ).warning(
        "Поиск недоступен после {} попыток по запросу «{}»",
        _SEARCH_FIELD_ATTEMPTS,
        spec.query,
    )
    raise SupplierError(f"поиск недоступен: поле поиска не появилось{detail}")


def _search_input_ready(session: McpSession, *, timeout_ms: int) -> bool:
    """Дождаться поля ввода и вернуть, появилось ли оно."""
    try:
        session.wait_for_selector(_SEARCH_INPUT_SELECTOR, timeout_ms=timeout_ms)
    except SupplierError:
        return False
    return True


def _open_search(
    session: McpSession,
    spec: QuerySpec,
    stats: QueryStats,
    classifier: ClassifierSettings | None,
    *,
    deadline: float | None = None,
    mcp_seconds: float = 0.0,
) -> SearchProbe | None:
    """Ввести запрос в строку поиска и дождаться первой выдачи."""
    try:
        _open_search_field(session, spec)
    except SupplierError:
        if _is_captcha_page(session):
            raise _CaptchaDetected(stats) from None
        raise
    try:
        session.type_text(spec.query, selector=_SEARCH_INPUT_SELECTOR, clear=True)
        session.press_key("Enter")
    except SupplierError as ex:
        stats.errors += 1
        _remember_error(stats, ex)
        logger.bind(error=ex, error_type=type(ex).__name__, query=spec.query).warning(
            "Не удалось ввести запрос «{}»", spec.query
        )
        raise
    return _await_cards(
        session,
        spec,
        stats,
        classifier,
        deadline=deadline,
        mcp_seconds=mcp_seconds,
    )


def _await_cards(
    session: McpSession,
    spec: QuerySpec,
    stats: QueryStats,
    classifier: ClassifierSettings | None,
    *,
    deadline: float | None = None,
    mcp_seconds: float = 0.0,
) -> SearchProbe | None:
    """Wait for result cards through the same probe the collector uses.

    The probe is the only source of which cards the page shows: waiting and
    extraction read the same candidate list.

    An explicit captcha in the URL or the text stops the query as before. A
    card timeout takes exactly one screenshot and asks Clef; an empty page is
    counted as ``empty``, a page Clef cannot judge as ``unavailable``. Neither
    raises: the next query or the next tick continues the work.

    With a window deadline the screenshot and the Clef call start only when
    the rest of the window still fits one MCP call: a nearly expired window
    stops the query instead of starting work it cannot finish. A page that
    keeps showing content links while extraction stays at zero is an
    extraction drift, not an empty page: the last probe is kept as evidence.
    """
    drift_probe: SearchProbe | None = None
    for attempt in range(_CARD_WAIT_ATTEMPTS):
        probe = probe_search_page(session)
        cards = extract_search_cards(probe)
        if cards:
            return probe
        if visible_content_count(probe) > 0:
            drift_probe = probe
        if _is_captcha_page(session):
            raise _CaptchaDetected(stats) from None
        if attempt + 1 >= _CARD_WAIT_ATTEMPTS:
            break
        if deadline is not None and deadline - time.monotonic() < mcp_seconds:
            logger.bind(query=spec.query).warning(
                "Дедлайн окна не оставляет времени на классификацию запроса «{}»", spec.query
            )
            raise _DeadlineReached(stats) from None
        _sleep_human(session, _CARD_POLL_SECONDS)

    if drift_probe is not None:
        logger.bind(
            query=spec.query,
            visible_cards=visible_content_count(drift_probe),
            cards=0,
            url=drift_probe.url,
        ).warning(
            "По запросу «{}» видны карточки, но извлечено 0: проба сохранена как drift",
            spec.query,
        )
        raise _ExtractionDrift(stats, drift_probe)

    if deadline is not None and deadline - time.monotonic() < mcp_seconds:
        logger.bind(query=spec.query).warning(
            "Дедлайн окна не оставляет времени на классификацию запроса «{}»", spec.query
        )
        raise _DeadlineReached(stats) from None
    settings = classifier if classifier is not None else _load_classifier_settings()
    verdict = _classify_page_after_timeout(session, settings)
    if verdict.kind is CaptchaKind.CAPTCHA:
        logger.bind(query=spec.query, score=verdict.score).warning(
            "Скриншот страницы по запросу «{}» показывает капчу", spec.query
        )
        raise _CaptchaDetected(stats) from None
    if verdict.kind is CaptchaKind.EMPTY:
        stats.empty += 1
        logger.bind(query=spec.query, kind=verdict.kind.value, score=verdict.score).info(
            "По запросу «{}» страница пуста, а не заблокирована", spec.query
        )
    else:
        stats.unavailable += 1
        logger.bind(query=spec.query, kind=verdict.kind.value, score=verdict.score).warning(
            "По запросу «{}» не удалось классифицировать страницу", spec.query
        )
    return None


def _has_no_more(dom: str) -> bool:
    """Вернуть, сообщает ли выдача, что результатов больше нет."""
    lowered = dom.lower()
    return any(marker in lowered for marker in _NO_MORE_MARKERS)


def _read_dom(session: McpSession, spec: QuerySpec, stats: QueryStats) -> str | None:
    try:
        return session.get_dom()
    except SupplierError as ex:
        stats.errors += 1
        _remember_error(stats, ex)
        logger.bind(error=ex, error_type=type(ex).__name__, query=spec.query).warning(
            "Не удалось прочитать выдачу по запросу «{}»", spec.query
        )
        return None


def _collect_cards(
    probe: SearchProbe,
    cfg: SupplierConfig,
    spec: QuerySpec,
    session: McpSession,
    seen: set[str],
    store: _StoreFound,
    limit: int | None,
    stats: QueryStats,
) -> None:
    """Store video cards of one probe snapshot.

    A card without a ``ref`` is skipped without a failure, as before.
    """
    cards = extract_search_cards(probe)
    usable = [card for card in cards if card.is_video and card.ref]
    for card in usable:
        stats.links_seen += 1
        outcome = _store_card(card, spec, cfg, session, seen, store, stats)
        if outcome == "found":
            stats.found += 1
        elif outcome == "duplicate":
            stats.duplicates += 1
        else:
            stats.errors += 1
        if limit is not None and stats.found >= limit:
            break


def _scroll_down(
    session: McpSession,
    cfg: SupplierConfig,
    spec: QuerySpec,
    stats: QueryStats,
) -> bool:
    try:
        session.scroll("down", random.randint(600, 1100))
    except SupplierError as ex:
        stats.errors += 1
        _remember_error(stats, ex)
        logger.bind(error=ex, error_type=type(ex).__name__, query=spec.query).warning(
            "Не удалось прокрутить выдачу по запросу «{}»", spec.query
        )
        return False
    _pause(session, cfg.pause_scroll_min, cfg.pause_scroll_max)
    return True


def _crawl_query(
    cfg: SupplierConfig,
    session: McpSession,
    spec: QuerySpec,
    seen: set[str],
    store: _StoreFound,
    limit: int | None,
    deadline: float,
    classifier: ClassifierSettings | None,
    *,
    budget_seconds: float | None = None,
) -> QueryStats:
    stats = QueryStats()
    probe = _open_search(
        session,
        spec,
        stats,
        classifier,
        deadline=deadline if budget_seconds is not None else None,
        mcp_seconds=budget_seconds or 0.0,
    )
    if probe is None:
        return stats

    scrolls = 0
    previous = -1
    unchanged = 0
    while True:
        dom = _read_dom(session, spec, stats)
        if dom is None:
            break
        if _looks_like_captcha_url(_current_url(session)) or _looks_like_captcha_text(dom):
            raise _CaptchaDetected(stats)

        _collect_cards(probe, cfg, spec, session, seen, store, limit, stats)
        if visible_content_count(probe) > 0 and stats.links_seen == 0:
            logger.bind(
                query=spec.query,
                visible_cards=visible_content_count(probe),
                cards=0,
                url=probe.url,
            ).warning(
                "По запросу «{}» видны карточки, но извлечено 0: проба сохранена как drift",
                spec.query,
            )
            raise _ExtractionDrift(stats, probe)
        if _has_no_more(dom) or (limit is not None and stats.found >= limit):
            break
        unchanged = unchanged + 1 if len(seen) == previous else 0
        previous = len(seen)
        if unchanged >= 2 or scrolls >= cfg.scrolls:
            break
        if time.monotonic() >= deadline:
            break
        if not _scroll_down(session, cfg, spec, stats):
            break
        scrolls += 1
        try:
            probe = probe_search_page(session)
        except SupplierError as ex:
            stats.errors += 1
            _remember_error(stats, ex)
            logger.bind(error=ex, error_type=type(ex).__name__, query=spec.query).warning(
                "Не удалось прочитать пробу после прокрутки по запросу «{}»", spec.query
            )
            break

    return stats


def open_feed(session: McpSession) -> None:
    """Open the TikTok home page in a ready browser session.

    Args:
        session: Page session of an open BitBrowser profile.

    Raises:
        SupplierError: The page did not open.
    """
    session.navigate(_HOME_URL, wait_until="domcontentloaded", timeout_ms=45_000)


def run_cycle_query(
    cfg: SupplierConfig,
    session: McpSession,
    spec: QuerySpec,
    cycle_id: int,
    sink: CollectedSink,
    *,
    deadline: float,
    mcp_seconds: float,
    classifier_settings: ClassifierSettings | None = None,
) -> QueryOutcome:
    """Run one search query of a collector window on a ready session.

    The window owns navigation and the profile, so this function only types
    the query, reads the cards and stores them with their cycle. A network
    failure is not raised: the outcome carries the stop reason instead.

    Args:
        cfg: Supplier settings of the query language.
        session: Page session of an open BitBrowser profile.
        spec: Query to type into the TikTok search box.
        cycle_id: Cycle the collected cards belong to.
        sink: Destination that stores a card with its cycle.
        deadline: ``time.monotonic()`` moment when the window must stop.
        mcp_seconds: Longest expected duration of one MCP call.
        classifier_settings: Clef settings for a card timeout; without them
            they are read from the environment on the first timeout.

    Returns:
        Card counters and the reason the query stopped.
    """

    def store(video: Video) -> bool:
        return sink.add_collected(video, cycle_id)

    try:
        stats = _crawl_query(
            cfg,
            session,
            spec,
            set(),
            store,
            None,
            deadline,
            classifier_settings,
            budget_seconds=mcp_seconds,
        )
    except _CaptchaDetected as exc:
        return _query_outcome(exc.stats, QueryStopReason.CAPTCHA)
    except _ExtractionDrift as exc:
        logger.bind(
            query=spec.query,
            visible_cards=visible_content_count(exc.probe),
            url=exc.probe.url,
            title=exc.probe.title,
        ).warning(
            "Запрос «{}» остановлен расхождением извлечения: links={}, stored={}",
            spec.query,
            exc.stats.links_seen,
            exc.stats.found,
        )
        return _query_outcome(
            exc.stats,
            QueryStopReason.EXTRACTION_DRIFT,
            evidence=ExtractionDrift(
                url=exc.probe.url,
                title=exc.probe.title,
                probe=exc.probe.to_payload(),
                visible_cards=visible_content_count(exc.probe),
            ),
        )
    except _DeadlineReached as exc:
        return _query_outcome(exc.stats, QueryStopReason.DEADLINE)
    except SupplierError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__, query=spec.query).warning(
            "Запрос «{}» прерван ошибкой", spec.query
        )
        return QueryOutcome(stop_reason=QueryStopReason.ERROR, error=ex)
    if stats.errors:
        logger.bind(
            query=spec.query,
            errors=stats.errors,
            links=stats.links_seen,
            stored=stats.found,
        ).warning(
            "Запрос «{}» завершился с ошибками MCP: ошибок {}, ссылок {}, сохранено {}",
            spec.query,
            stats.errors,
            stats.links_seen,
            stats.found,
        )
        return _query_outcome(stats, QueryStopReason.ERROR)
    return _query_outcome(stats, QueryStopReason.DONE)


def _query_outcome(
    stats: QueryStats,
    reason: QueryStopReason,
    *,
    evidence: ExtractionDrift | None = None,
) -> QueryOutcome:
    """Map query counters to the collector outcome."""
    return QueryOutcome(
        stop_reason=reason,
        links=stats.links_seen,
        dups=stats.duplicates,
        stored=stats.found,
        error=stats.error,
        evidence=evidence,
    )
