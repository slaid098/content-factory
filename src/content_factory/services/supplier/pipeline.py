"""Проход по одному языку: остатки, поиск, фильтр, классификатор и скачивание."""

from __future__ import annotations

import time
from collections.abc import Sequence

from loguru import logger

from content_factory.config.settings import ClassifierSettings
from content_factory.schemas.supplier.progress import Budget, LanguageCounters
from content_factory.schemas.supplier.results import (
    DownloadResult,
    FindResult,
    LanguageResult,
    StopReason,
)
from content_factory.schemas.supplier.search import QuerySpec
from content_factory.schemas.supplier.settings import SupplierConfig
from content_factory.schemas.supplier.video import (
    STATUS_APPROVED,
    STATUS_FOUND,
)
from content_factory.services.supplier.descriptions import (
    check_approved_descriptions,
    resolve_classifier,
)
from content_factory.services.supplier.downloader import Downloader
from content_factory.services.supplier.filter import Filter
from content_factory.services.supplier.finder import Finder
from content_factory.services.supplier.frames import check_downloaded
from content_factory.services.supplier.mcp import McpClient
from content_factory.services.supplier.planning import plan_candidates
from content_factory.services.supplier.repository import Repository


def _expired(deadline: float) -> bool:
    """Return whether the run deadline has passed."""
    return time.monotonic() >= deadline


def _filter_pending(
    cfg: SupplierConfig,
    repo: Repository,
    filter_stage: Filter,
    budget: Budget,
    deadline: float,
    counters: LanguageCounters,
) -> StopReason | None:
    """Filter found videos while the run budget and deadline allow it."""
    if budget.filters <= 0:
        return None
    pending = repo.list_videos(
        STATUS_FOUND,
        language=cfg.language,
        limit=budget.filters,
    )
    if not pending:
        return None
    if _expired(deadline):
        return StopReason.DURATION_EXCEEDED
    filter_result = filter_stage.filter(limit=budget.filters, deadline=deadline)
    counters.absorb_filter(filter_result)
    budget.filters -= len(pending)
    return None


def _download_approved(
    cfg: SupplierConfig,
    repo: Repository,
    downloader: Downloader,
    target: int,
    need: int,
    deadline: float,
    counters: LanguageCounters,
) -> tuple[int, StopReason | None, DownloadResult]:
    """Download approved videos and return the refreshed deficit and result."""
    if not repo.list_videos(STATUS_APPROVED, language=cfg.language, limit=1):
        return need, None, DownloadResult()
    if _expired(deadline):
        return need, StopReason.DURATION_EXCEEDED, DownloadResult()
    download_result = downloader.download(limit=need)
    counters.absorb_download(download_result)
    refreshed = max(0, target - repo.downloaded_count(cfg.language))
    return refreshed, None, download_result


def _download_and_check(
    cfg: SupplierConfig,
    repo: Repository,
    downloader: Downloader,
    target: int,
    need: int,
    deadline: float,
    counters: LanguageCounters,
    settings: ClassifierSettings,
    check_frames: bool,
) -> tuple[int, StopReason | None]:
    """Download approved videos and remove the ones rejected by their frames."""
    need, stopped, downloads = _download_approved(
        cfg,
        repo,
        downloader,
        target,
        need,
        deadline,
        counters,
    )
    if stopped is not None or not check_frames:
        return need, stopped
    checked = check_downloaded(cfg, repo, downloads.downloaded, settings)
    removed = checked.rejected + checked.retried
    if removed:
        counters.frame_rejected += checked.rejected
        counters.downloaded -= removed
        need = max(0, target - repo.downloaded_count(cfg.language))
    return need, None


def _exhausted_reason(counters: LanguageCounters, no_queries: bool) -> StopReason:
    """Choose the stop reason when there is nothing left to search."""
    if no_queries:
        return StopReason.NO_QUERIES
    if counters.attempts > 0 and counters.downloaded == 0:
        return StopReason.NO_PROGRESS
    return StopReason.QUERIES_EXHAUSTED


def _download_stop(
    counters: LanguageCounters,
    need: int,
    index: int,
    query_count: int,
    budget: Budget,
    no_queries: bool,
) -> StopReason | None:
    """Choose the stop reason after a download pass, if the run must stop."""
    if need <= 0:
        return StopReason.TARGET_REACHED
    if index >= query_count or budget.queries <= 0:
        return _exhausted_reason(counters, no_queries)
    if budget.filters <= 0:
        return StopReason.STOCK_SHORTFALL
    return None


def _search(
    finder: Finder,
    queries: Sequence[QuerySpec],
    index: int,
    need: int,
    budget: Budget,
    counters: LanguageCounters,
    deadline: float,
) -> tuple[int, FindResult]:
    """Run one finder batch and advance the query position."""
    batch = list(queries[index : index + budget.queries])
    limit = plan_candidates(need, budget.filters)
    find_result = finder.find(batch, limit, deadline)
    counters.absorb_find(find_result)
    budget.queries -= find_result.queries_run
    return index + find_result.queries_run, find_result


def run_language(
    cfg: SupplierConfig,
    *,
    repo: Repository,
    mcp: McpClient,
    queries: Sequence[QuerySpec],
    target: int,
    budget: Budget,
    deadline: float,
    no_queries: bool = False,
    classifier_settings: ClassifierSettings | None = None,
) -> LanguageResult:
    """Выполнить производство одного языка до цели или исчерпания ресурсов.

    Сначала дорабатываются найденные и одобренные видео прошлых запусков,
    затем ищутся новые. Капча и истёкший дедлайн немедленно прекращают язык.

    Args:
        cfg: Настройки языка, включая каталог контента.
        repo: Репозиторий поставщика.
        mcp: Открытый клиент BitBrowser MCP.
        queries: Запросы языка в порядке выполнения.
        target: Цель языка: уже скачанное плюс доля плана.
        budget: Общие лимиты запуска, уменьшаются на использованное.
        deadline: Момент ``time.monotonic()``, после которого работать нельзя.
        no_queries: У языка нет ни одного запроса; после добора остатков
            причина остановки — ``NO_QUERIES``.
        classifier_settings: Настройки классификатора; без них читаются из
            окружения. Выключенный классификатор не меняет прежний проход.

    Returns:
        Итог языка и причина остановки.
    """
    need = target - repo.downloaded_count(cfg.language)
    if need <= 0:
        return LanguageResult(downloaded=0, stop_reason=StopReason.TARGET_REACHED)

    classifier, enabled = resolve_classifier(classifier_settings, cfg.language)

    finder = Finder(cfg, repo, mcp)
    filter_stage = Filter(cfg, repo)
    downloader = Downloader(cfg, repo)
    counters = LanguageCounters()
    checked: set[str] = set()
    index = 0

    while True:
        if _expired(deadline):
            return counters.result(StopReason.DURATION_EXCEEDED)

        stopped = _filter_pending(cfg, repo, filter_stage, budget, deadline, counters)
        if stopped is not None:
            return counters.result(stopped)

        if enabled:
            counters.classifier_rejected += check_approved_descriptions(
                cfg,
                repo,
                classifier,
                checked,
            )

        need, stopped = _download_and_check(
            cfg,
            repo,
            downloader,
            target,
            need,
            deadline,
            counters,
            classifier,
            enabled,
        )
        if stopped is not None:
            return counters.result(stopped)

        stopped = _download_stop(counters, need, index, len(queries), budget, no_queries)
        if stopped is not None:
            return counters.result(stopped)

        if _expired(deadline):
            return counters.result(StopReason.DURATION_EXCEEDED)
        index, find_result = _search(finder, queries, index, need, budget, counters, deadline)

        if find_result.captcha:
            return counters.result(StopReason.CAPTCHA, find_result.blocked_until)
        if find_result.queries_run == 0 and find_result.found == 0:
            return counters.result(StopReason.NO_PROGRESS)
        logger.bind(language=cfg.language).info(
            "Язык {}: нужно {}, найдено {}, запросов {}",
            cfg.language,
            need,
            find_result.found,
            find_result.queries_run,
        )
