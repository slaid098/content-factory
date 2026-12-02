"""Поиск видео TikTok в ленте через действия BitBrowser MCP."""

from __future__ import annotations

import random
import re
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta

from loguru import logger

from content_factory.config.settings import ClassifierSettings, load_classifier_settings
from content_factory.exceptions.errors import ConfigError, SupplierError
from content_factory.schemas.supplier.captcha import CaptchaKind, CaptchaVerdict
from content_factory.schemas.supplier.collect import QueryOutcome, QueryStopReason
from content_factory.schemas.supplier.ports import CollectedSink, FoundSink
from content_factory.schemas.supplier.progress import FindTotals, QueryStats
from content_factory.schemas.supplier.results import FindResult
from content_factory.schemas.supplier.search import QuerySpec, SearchCard
from content_factory.schemas.supplier.settings import SupplierConfig
from content_factory.schemas.supplier.video import Video
from content_factory.services.supplier.captcha import classify_page
from content_factory.services.supplier.captcha import (
    looks_like_captcha_text as _looks_like_captcha_text,
)
from content_factory.services.supplier.captcha import (
    looks_like_captcha_url as _looks_like_captcha_url,
)
from content_factory.services.supplier.mcp import McpClient
from content_factory.services.supplier.mcp_session import McpSession

_HOME_URL = "https://www.tiktok.com/"
_SEARCH_BOX_SELECTOR = '[role="searchbox"]'
# Свёрнутая шапка держит input[name="q"] в DOM, но он не виден. Ждём и печатаем
# ровно в видимое поле: невидимое не должно считаться найденным.
_SEARCH_INPUT_SELECTOR = 'input[name="q"]:visible'
# Выдача «Лучшее» смешивает видео и фото: ждём любую видимую карточку, иначе
# страница из одних фото считается пустой и запрос падает по таймауту.
_CARD_SELECTOR = 'a[href*="/video/"]:visible, a[href*="/photo/"]:visible'
_NO_MORE_MARKERS = ("результатов больше нет", "no more results")
_CAPTCHA_EXTRA_PAUSE_CHANCE = 0.15
_CAPTCHA_EXTRA_PAUSE_MIN = 20.0
_CAPTCHA_EXTRA_PAUSE_MAX = 40.0
_HUMAN_IDLE_CHUNK_MIN = 8.0
_HUMAN_IDLE_CHUNK_MAX = 14.0

_HREF_RE = re.compile(r'href="([^"]*)"')
# MCP отдаёт ref либо коротким ``rN``, либо 32-символьным hex-id элемента.
_REF_RE = re.compile(r"\[(r\d+|[0-9a-f]{32})\]", re.IGNORECASE)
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


_StoreFound = Callable[[Video], bool]


def parse_search_dom(dom: str) -> list[SearchCard]:
    """Разобрать карточки видео из упрощённого DOM поиска TikTok.

    Каждая ссылка ``AVideoContainer`` — карточка. Строка ``video-count``
    закрывает карточку, но её число относится к лайкам и игнорируется.

    Args:
        dom: Упрощённый DOM, который вернуло действие MCP ``dom``.

    Returns:
        Карточки в порядке DOM.
    """
    cards: list[SearchCard] = []
    pending: tuple[str, str] | None = None

    def flush() -> None:
        nonlocal pending
        if pending is None:
            return
        href, ref = pending
        cards.append(
            SearchCard(
                href_prefix=href,
                ref=ref,
                is_video="/video/" in href,
            )
        )
        pending = None

    for line in dom.splitlines():
        if "AVideoContainer" in line and "href=" in line:
            flush()
            href_match = _HREF_RE.search(line)
            ref_match = _REF_RE.search(line)
            if href_match is not None and ref_match is not None:
                pending = (href_match.group(1), ref_match.group(1))
            continue
        if pending is not None and "video-count" in line:
            flush()

    flush()
    return cards


def _normalize_url(url: str) -> str:
    value = url.strip()
    if value.startswith("//"):
        return f"https:{value}"
    if value.startswith("/"):
        return f"https://www.tiktok.com{value}"
    return value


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
        return CaptchaVerdict(CaptchaKind.UNAVAILABLE, 0.0)
    url = _current_url(session)
    try:
        dom = session.get_dom(
            max_depth=10,
            max_children=50,
            max_output_chars=30_000,
            text_max_length=200,
        )
    except SupplierError:
        dom = ""
    try:
        png = session.screenshot()
    except SupplierError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось снять скриншот страницы для классификации"
        )
        return CaptchaVerdict(CaptchaKind.UNAVAILABLE, 0.0)
    return classify_page(url, dom, png, settings)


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


def _blocked_until(cfg: SupplierConfig) -> str:
    seconds = random.randint(cfg.captcha_cooldown_min, cfg.captcha_cooldown_max)
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()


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
) -> str:
    try:
        full_url = _resolve_ref(session, card.ref)
    except SupplierError as ex:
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
        logger.bind(error=ex, error_type=type(ex).__name__, video_id=video_id).error(
            "Не удалось сохранить видео {}", video_id
        )
        return "error"
    return "found" if inserted else "duplicate"


def _open_search_field(session: McpSession, spec: QuerySpec) -> bool:
    """Открыть поле поиска кликом по строке, если оно ещё не открыто."""
    if _search_input_ready(session, timeout_ms=2_000):
        return True
    try:
        session.click(selector=_SEARCH_BOX_SELECTOR)
    except SupplierError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__, query=spec.query).debug(
            "Клик по строке поиска не удался по запросу «{}»", spec.query
        )
    if _search_input_ready(session, timeout_ms=10_000):
        return True
    logger.bind(query=spec.query).warning(
        "Поле поиска не появилось за 10 секунд по запросу «{}»", spec.query
    )
    return False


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
) -> bool:
    """Ввести запрос в строку поиска и дождаться первой выдачи."""
    if not _open_search_field(session, spec):
        if _is_captcha_page(session):
            raise _CaptchaDetected(stats)
        stats.errors += 1
        return False
    try:
        session.type_text(spec.query, selector=_SEARCH_INPUT_SELECTOR, clear=True)
        session.press_key("Enter")
    except SupplierError as ex:
        stats.errors += 1
        logger.bind(error=ex, error_type=type(ex).__name__, query=spec.query).warning(
            "Не удалось ввести запрос «{}»", spec.query
        )
        return False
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
) -> bool:
    """Wait for the result cards and classify the page when they never come.

    An explicit captcha in the URL or the text stops the query as before. A
    card timeout takes exactly one screenshot and asks Clef; an empty page is
    counted as ``empty``, a page Clef cannot judge as ``unavailable``. Neither
    raises: the next query or the next tick continues the work.

    With a window deadline the screenshot and the Clef call start only when
    the rest of the window still fits one MCP call: a nearly expired window
    stops the query instead of starting work it cannot finish.
    """
    try:
        session.wait_for_selector(_CARD_SELECTOR, timeout_ms=20_000)
    except SupplierError:
        if _is_captcha_page(session):
            raise _CaptchaDetected(stats) from None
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
        return False
    return True


def _has_no_more(dom: str) -> bool:
    """Вернуть, сообщает ли выдача, что результатов больше нет."""
    lowered = dom.lower()
    return any(marker in lowered for marker in _NO_MORE_MARKERS)


def _read_dom(session: McpSession, spec: QuerySpec, stats: QueryStats) -> str | None:
    try:
        return session.get_dom()
    except SupplierError as ex:
        stats.errors += 1
        logger.bind(error=ex, error_type=type(ex).__name__, query=spec.query).warning(
            "Не удалось прочитать выдачу по запросу «{}»", spec.query
        )
        return None


def _collect_cards(
    dom: str,
    cfg: SupplierConfig,
    spec: QuerySpec,
    session: McpSession,
    seen: set[str],
    store: _StoreFound,
    limit: int | None,
    stats: QueryStats,
) -> None:
    for card in parse_search_dom(dom):
        if not card.is_video or not card.ref:
            continue
        stats.links_seen += 1
        outcome = _store_card(card, spec, cfg, session, seen, store)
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
    if not _open_search(
        session,
        spec,
        stats,
        classifier,
        deadline=deadline if budget_seconds is not None else None,
        mcp_seconds=budget_seconds or 0.0,
    ):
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

        _collect_cards(dom, cfg, spec, session, seen, store, limit, stats)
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

    return stats


def _crawl_one(
    cfg: SupplierConfig,
    session: McpSession,
    spec: QuerySpec,
    seen: set[str],
    store: _StoreFound,
    limit: int,
    totals: FindTotals,
    deadline: float,
    classifier: ClassifierSettings | None,
) -> bool:
    """Crawl one query and absorb its counters; False means captcha stop."""
    try:
        stats = _crawl_query(cfg, session, spec, seen, store, limit, deadline, classifier)
    except _CaptchaDetected as exc:
        totals.absorb(exc.stats)
        totals.captcha = True
        totals.blocked_until = _blocked_until(cfg)
        logger.bind(query=spec.query).warning(
            "TikTok показал капчу на запросе «{}»; finder остановлен", spec.query
        )
        return False
    except SupplierError as ex:
        totals.errors += 1
        totals.queries_run += 1
        logger.bind(error=ex, error_type=type(ex).__name__, query=spec.query).error(
            "Ошибка MCP на запросе «{}»", spec.query
        )
        return True

    totals.absorb(stats)
    logger.bind(query=spec.query).info(
        "Запрос «{}»: links={}, stored={}, dup={}, errors={}, empty={}, unavailable={}",
        spec.query,
        stats.links_seen,
        stats.found,
        stats.duplicates,
        stats.errors,
        stats.empty,
        stats.unavailable,
    )
    return True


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
    except _DeadlineReached as exc:
        return _query_outcome(exc.stats, QueryStopReason.DEADLINE)
    except SupplierError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__, query=spec.query).warning(
            "Запрос «{}» прерван ошибкой MCP", spec.query
        )
        return QueryOutcome(stop_reason=QueryStopReason.ERROR)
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


def _query_outcome(stats: QueryStats, reason: QueryStopReason) -> QueryOutcome:
    """Map query counters to the collector outcome."""
    return QueryOutcome(
        stop_reason=reason,
        links=stats.links_seen,
        dups=stats.duplicates,
        stored=stats.found,
    )


def find_videos(
    cfg: SupplierConfig,
    queries: Sequence[QuerySpec],
    limit: int,
    sink: FoundSink,
    mcp: McpClient,
    *,
    deadline: float,
    classifier_settings: ClassifierSettings | None = None,
) -> FindResult:
    """Собрать видео из поисковой ленты TikTok.

    Профиль BitBrowser должен быть уже открыт вызывающим кодом: за один
    производственный прогон он открывается один раз на все языки. Сессия
    ограничена ``cfg.session_queries`` запросами и моментом ``deadline``.

    Args:
        cfg: Настройки MCP, профиля, сессии и пауз.
        queries: Поисковые запросы в порядке выполнения.
        limit: Максимум новых видео, которые нужно сохранить.
        sink: Получатель найденных видео.
        mcp: Открытый клиент BitBrowser MCP.
        deadline: Момент ``time.monotonic()``, после которого работать нельзя.
        classifier_settings: Настройки Клева для классификации страницы; без
            них читаются из окружения при первом таймауте карточек.

    Returns:
        Счётчики прогона и признак капчи.

    Raises:
        SupplierError: Профиль BitBrowser не настроен или главная страница
            TikTok не открылась.
    """
    if not cfg.profile_id:
        raise SupplierError("SUPPLIER_PROFILE_ID не задан: укажите ID профиля BitBrowser")
    if limit <= 0 or not queries:
        return FindResult()
    if time.monotonic() >= deadline:
        return FindResult()

    session = mcp.session(cfg.profile_id)
    open_feed(session)
    _pause(session, cfg.page_settle_min, cfg.page_settle_max)
    totals = FindTotals()
    seen: set[str] = set()
    index = 0

    while (
        index < len(queries)
        and totals.found < limit
        and totals.queries_run < cfg.session_queries
        and time.monotonic() < deadline
    ):
        spec = queries[index]
        index += 1
        if not _crawl_one(
            cfg,
            session,
            spec,
            seen,
            sink.add_found,
            limit - totals.found,
            totals,
            deadline,
            classifier_settings,
        ):
            break
        if totals.found >= limit or time.monotonic() >= deadline:
            break
        if index < len(queries):
            _sleep_human(session, cfg.search_pause)
            if random.random() < _CAPTCHA_EXTRA_PAUSE_CHANCE:
                _pause(session, _CAPTCHA_EXTRA_PAUSE_MIN, _CAPTCHA_EXTRA_PAUSE_MAX)

    return FindResult(
        found=totals.found,
        duplicates=totals.duplicates,
        queries_run=totals.queries_run,
        links_seen=totals.links_seen,
        errors=totals.errors,
        captcha=totals.captcha,
        blocked_until=totals.blocked_until,
    )


class Finder:
    """Этап поиска: одна порция видео из ленты по списку запросов."""

    def __init__(
        self,
        cfg: SupplierConfig,
        sink: FoundSink,
        mcp: McpClient,
        classifier_settings: ClassifierSettings | None = None,
    ) -> None:
        """Создать этап поиска.

        Args:
            cfg: Настройки поставщика.
            sink: Получатель найденных видео.
            mcp: Открытый клиент BitBrowser MCP.
            classifier_settings: Настройки Клева для классификации страницы;
                без них читаются из окружения при первом таймауте карточек.
        """
        self._cfg = cfg
        self._sink = sink
        self._mcp = mcp
        self._classifier_settings = classifier_settings

    def find(self, queries: Sequence[QuerySpec], limit: int, deadline: float) -> FindResult:
        """Выполнить одну порцию поиска.

        Args:
            queries: Поисковые запросы в порядке выполнения.
            limit: Максимум новых видео.
            deadline: Момент ``time.monotonic()``, после которого работать нельзя.

        Returns:
            Счётчики порции.
        """
        return find_videos(
            self._cfg,
            queries,
            limit,
            self._sink,
            self._mcp,
            deadline=deadline,
            classifier_settings=self._classifier_settings,
        )
