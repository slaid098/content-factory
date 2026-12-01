"""Проход по одному языку: остатки, поиск, фильтр, классификатор и скачивание."""

from __future__ import annotations

import time
from collections.abc import Sequence
from pathlib import Path

from loguru import logger

from content_factory.config.settings import ClassifierSettings, load_classifier_settings
from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.supplier import LlmError
from content_factory.exceptions.titles import TitleError
from content_factory.schemas.supplier.progress import Budget, LanguageCounters
from content_factory.schemas.supplier.results import (
    DownloadResult,
    FindResult,
    LanguageResult,
    StopReason,
    Verdict,
)
from content_factory.schemas.supplier.search import QuerySpec
from content_factory.schemas.supplier.settings import SupplierConfig
from content_factory.schemas.supplier.video import (
    STATUS_APPROVED,
    STATUS_FOUND,
    DownloadedVideo,
)
from content_factory.services.supplier.classifier import classify_description, classify_frames
from content_factory.services.supplier.downloader import Downloader
from content_factory.services.supplier.filter import Filter
from content_factory.services.supplier.finder import Finder
from content_factory.services.supplier.mcp import McpClient
from content_factory.services.supplier.planning import plan_candidates
from content_factory.services.supplier.repository import Repository
from content_factory.services.titles import extract_frames

_QUARANTINE_DIR = "quarantine"
_QUARANTINE_SUPPLIER = "supplier"


def _expired(deadline: float) -> bool:
    """Return whether the run deadline has passed."""
    return time.monotonic() >= deadline


def _classifier_available(settings: ClassifierSettings, language: str) -> bool:
    """Return whether both checks may run and warn once when they may not."""
    if settings.enabled and settings.api_key is not None:
        return True
    reason = "CLASSIFIER_ENABLED=false" if not settings.enabled else "нет OPENAI_API_KEY"
    logger.bind(language=language).warning("Классификатор видео отключён: {}", reason)
    return False


def _classifier_plan(
    settings: ClassifierSettings | None,
    language: str,
) -> tuple[ClassifierSettings, bool, bool]:
    """Resolve the classifier switch and warn once when the frame check is off."""
    resolved = settings or load_classifier_settings()
    enabled = _classifier_available(resolved, language)
    check_frames = enabled and bool(resolved.vision_model.strip())
    if enabled and not check_frames:
        logger.bind(language=language).warning(
            "Проверка кадров отключена: CLASSIFIER_VISION_MODEL пуст"
        )
    return resolved, enabled, check_frames


def _description_reason(verdict: Verdict) -> str | None:
    """Map the description verdict to the first rejection reason."""
    if not verdict.language_ok:
        return "classifier_language"
    if verdict.children:
        return "classifier_children"
    if not verdict.adult:
        return "classifier_adult"
    if verdict.off_topic:
        return "classifier_off_topic"
    return None


def _frame_reason(verdict: Verdict) -> str | None:
    """Map the frame verdict to the first rejection reason."""
    if not verdict.language_ok:
        return "frame_language"
    if verdict.children:
        return "frame_children"
    if verdict.off_topic or not verdict.adult:
        return "frame_off_topic"
    return None


def _classify_approved(
    cfg: SupplierConfig,
    repo: Repository,
    settings: ClassifierSettings,
    counters: LanguageCounters,
    checked: set[str],
) -> None:
    """Check every approved video once, independently of the filter budget.

    The downloader takes any approved video, so limiting this check to the
    remaining filter budget would let unchecked videos into the stock.
    """
    for video in repo.list_videos(STATUS_APPROVED, language=cfg.language):
        if video.video_id in checked:
            continue
        checked.add(video.video_id)
        if not video.description.strip():
            continue
        try:
            verdict = classify_description(
                cfg.language,
                video.query,
                video.description,
                settings,
            )
        except LlmError as ex:
            logger.bind(
                video_id=video.video_id,
                error=ex,
                error_type=type(ex).__name__,
            ).warning("Не удалось проверить описание {}", video.video_id)
            continue
        reason = _description_reason(verdict)
        if reason is None:
            continue
        try:
            repo.save_rejection(video, reason)
        except SupplierError as ex:
            logger.bind(
                video_id=video.video_id,
                error=ex,
                error_type=type(ex).__name__,
            ).error("Не удалось сохранить отказ {}", video.video_id)
            continue
        counters.classifier_rejected += 1
        logger.bind(video_id=video.video_id, reason=reason).info(
            "Видео {} отклонено: {}",
            video.video_id,
            reason,
        )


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
    filter_result = filter_stage.filter(limit=budget.filters)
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


def _extract(item: DownloadedVideo, repo: Repository) -> tuple[bytes, ...]:
    """Extract frames of one downloaded video, treating a failure as no frames."""
    try:
        return extract_frames(Path(item.path), repo.video_duration(item.video.video_id))
    except TitleError as ex:
        logger.bind(
            video_id=item.video.video_id,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось извлечь кадры {}", item.video.video_id)
        return ()


def _frame_rejection(
    cfg: SupplierConfig,
    repo: Repository,
    item: DownloadedVideo,
    settings: ClassifierSettings,
) -> str | None:
    """Check frames of one item and return its rejection reason, if any."""
    frames = _extract(item, repo)
    if not frames:
        return "frame_check_unavailable"
    try:
        verdict = classify_frames(cfg.language, item.video.query, frames, settings)
    except LlmError as ex:
        logger.bind(
            video_id=item.video.video_id,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось проверить кадры {}", item.video.video_id)
        return "frame_check_unavailable"
    return _frame_reason(verdict)


def _quarantine(cfg: SupplierConfig, path: Path) -> Path | None:
    """Move a file outside the content root so the stock never sees it."""
    destination = (
        cfg.db_path.parent.parent
        / _QUARANTINE_DIR
        / _QUARANTINE_SUPPLIER
        / cfg.language
        / path.name
    )
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        path.replace(destination)
    except OSError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).error(
            "Не удалось перенести {} в карантин",
            path,
        )
        return None
    return destination


def _discard(
    cfg: SupplierConfig,
    repo: Repository,
    item: DownloadedVideo,
    reason: str,
) -> None:
    """Remove the file from the stock first, then the download row.

    A file that cannot be deleted is moved to quarantine outside the content
    root. When neither works the database row stays untouched and the run
    fails, so the next tick can retry instead of silently serving the file.
    """
    path = Path(item.path)
    quarantined: Path | None = None
    try:
        path.unlink(missing_ok=True)
        removed = not path.exists()
    except OSError as ex:
        logger.bind(
            video_id=item.video.video_id,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось удалить файл {}, переношу в карантин", path)
        if path.exists():
            quarantined = _quarantine(cfg, path)
        removed = quarantined is not None or not path.exists()
    if not removed:
        logger.bind(video_id=item.video.video_id, path=path).error(
            "Файл {} остался в стоке: видео {} не помечено отклонённым",
            path,
            item.video.video_id,
        )
        raise SupplierError(f"не удалось убрать файл {path} из стока")
    try:
        repo.remove_download(item.video.video_id, reason)
    except SupplierError as ex:
        logger.bind(
            video_id=item.video.video_id,
            error=ex,
            error_type=type(ex).__name__,
        ).error("Не удалось удалить скачивание {}", item.video.video_id)
    if quarantined is None:
        logger.bind(video_id=item.video.video_id, reason=reason).info(
            "Видео {} удалено: {}",
            item.video.video_id,
            reason,
        )
    else:
        logger.bind(video_id=item.video.video_id, reason=reason).info(
            "Видео {} убрано из стока в карантин {}: {}",
            item.video.video_id,
            quarantined,
            reason,
        )


def _check_downloaded(
    cfg: SupplierConfig,
    repo: Repository,
    items: Sequence[DownloadedVideo],
    settings: ClassifierSettings,
    counters: LanguageCounters,
) -> int:
    """Check frames of downloaded videos and remove every rejected one."""
    rejected = 0
    for item in items:
        reason = _frame_rejection(cfg, repo, item, settings)
        if reason is None:
            continue
        _discard(cfg, repo, item, reason)
        counters.frame_rejected += 1
        rejected += 1
    return rejected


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
    removed = _check_downloaded(cfg, repo, downloads.downloaded, settings, counters)
    if removed:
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

    classifier, enabled, check_frames = _classifier_plan(classifier_settings, cfg.language)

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
            _classify_approved(cfg, repo, classifier, counters, checked)

        need, stopped = _download_and_check(
            cfg,
            repo,
            downloader,
            target,
            need,
            deadline,
            counters,
            classifier,
            check_frames,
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
