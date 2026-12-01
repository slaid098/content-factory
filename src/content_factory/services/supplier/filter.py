"""Фильтр метаданных для видео, найденных в ленте TikTok."""

from __future__ import annotations

import time
from collections.abc import Collection, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import cast

from loguru import logger

from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.supplier import PermanentVideoError
from content_factory.schemas.supplier.ports import FilterSink, ProbeFn
from content_factory.schemas.supplier.results import FilterDecision, FilterResult
from content_factory.schemas.supplier.settings import SupplierConfig
from content_factory.schemas.supplier.video import STATUS_FOUND, Video, VideoMetadata
from content_factory.services.supplier.metadata import fetch_video_metadata
from content_factory.services.supplier.proxy import resolve_proxy
from content_factory.services.supplier.repository import Repository
from content_factory.services.supplier.rules import evaluate

_PROBE_ATTEMPTS = 2
_MAX_VIDEOS_PER_AUTHOR = 1


def _record_decision(
    sink: FilterSink,
    video: Video,
    metadata: VideoMetadata,
    decision: FilterDecision,
) -> None:
    try:
        sink.save_decision(video, metadata, decision)
    except SupplierError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).error(
            "Не удалось сохранить решение {}", video.video_id
        )


def _record_failure(sink: FilterSink, video: Video, reason: str) -> None:
    try:
        sink.save_failure(video, reason)
    except SupplierError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).error(
            "Не удалось сохранить ошибку фильтра {}", video.video_id
        )


def _record_rejection(sink: FilterSink, video: Video, reason: str) -> None:
    try:
        sink.save_rejection(video, reason)
    except SupplierError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).error(
            "Не удалось сохранить отказ фильтра {}", video.video_id
        )


def _default_probe(cfg: SupplierConfig) -> ProbeFn:
    proxy = resolve_proxy(cfg)

    def probe(url: str) -> VideoMetadata:
        return fetch_video_metadata(url, proxy=proxy, timeout=30)

    return probe


def _probe_video(video: Video, probe: ProbeFn, pause: float) -> VideoMetadata | None:
    last_error: SupplierError | None = None
    for _ in range(_PROBE_ATTEMPTS):
        try:
            metadata = probe(video.url)
        except PermanentVideoError:
            raise
        except SupplierError as ex:
            last_error = ex
            continue
        if pause > 0:
            time.sleep(pause)
        return metadata

    if pause > 0:
        time.sleep(pause)
    error = cast(SupplierError, last_error)
    logger.bind(error=error, error_type=type(error).__name__).warning(
        "Не удалось получить метаданные {}", video.video_id
    )
    return None


def _process_author(
    cfg: SupplierConfig,
    videos: Sequence[Video],
    sink: FilterSink,
    probe: ProbeFn,
    deadline: float | None,
) -> tuple[list[Video], int, int]:
    approved: list[Video] = []
    rejected = 0
    failed = 0

    for video in videos:
        if len(approved) >= _MAX_VIDEOS_PER_AUTHOR:
            break
        if deadline is not None and time.monotonic() >= deadline:
            # Остаток найденного проверит следующий тик: короткая сессия
            # важнее полного прохода фильтра.
            break
        try:
            metadata = _probe_video(video, probe, cfg.filter_pause)
        except PermanentVideoError as ex:
            # Удалённое видео не вернётся: это постоянная ошибка, а не сеть.
            logger.bind(
                video_id=video.video_id,
                error=ex,
                error_type=type(ex).__name__,
            ).warning("Видео {} недоступно: {}", video.video_id, ex)
            _record_failure(sink, video, "metadata_gone")
            failed += 1
            continue
        if metadata is None:
            # Сеть, 407 и таймауты — не постоянная ошибка: видео остаётся
            # в found и повторяется фильтром на следующем тике.
            failed += 1
            continue

        decision = evaluate(metadata, cfg)
        _record_decision(sink, video, metadata, decision)
        if decision.approved:
            approved.append(video)
        else:
            rejected += 1
            logger.bind(video_id=video.video_id, reason=decision.reason).info(
                "Видео {} отклонено: {}", video.video_id, decision.reason
            )

    return approved, rejected, failed


def filter_videos(
    cfg: SupplierConfig,
    videos: Sequence[Video],
    known_ids: Collection[str],
    used_authors: Collection[str],
    sink: FilterSink,
    probe: ProbeFn | None = None,
    deadline: float | None = None,
) -> FilterResult:
    """Проверить найденные видео по метаданным и занятым авторам.

    Args:
        cfg: Настройки с лимитами фильтров и числом потоков.
        videos: Найденные видео для проверки.
        known_ids: Идентификаторы видео с финальным статусом.
        used_authors: Авторы, у которых уже есть скачанное видео.
        sink: Получатель каждого решения.
        probe: Необязательный загрузчик метаданных; по умолчанию HTTP.
        deadline: Момент ``time.monotonic()``, после которого новые видео
            не проверяются; остаток остаётся в ``found``.

    Returns:
        Одобренные видео и счётчики отказов и сбоев.
    """
    if not videos:
        return FilterResult()

    known = set(known_ids)
    used = set(used_authors)
    groups: dict[str, list[Video]] = {}
    order: dict[str, int] = {}
    seen: set[str] = set()
    rejected = 0

    for video in videos:
        if video.video_id in seen:
            continue
        seen.add(video.video_id)
        order[video.video_id] = len(order)
        if video.video_id in known:
            _record_rejection(sink, video, "already_known")
            rejected += 1
            continue
        if video.author in used:
            _record_rejection(sink, video, "author_used")
            rejected += 1
            continue
        groups.setdefault(video.author, []).append(video)

    if not groups:
        return FilterResult(rejected=rejected)

    probe_fn = probe or _default_probe(cfg)
    approved: list[Video] = []
    failed = 0

    with ThreadPoolExecutor(max_workers=cfg.probe_workers) as pool:
        results = pool.map(
            lambda items: _process_author(cfg, items, sink, probe_fn, deadline),
            groups.values(),
        )
        for author_approved, author_rejected, author_failed in results:
            approved.extend(author_approved)
            rejected += author_rejected
            failed += author_failed

    approved.sort(key=lambda video: order[video.video_id])
    return FilterResult(approved=tuple(approved), rejected=rejected, failed=failed)


class Filter:
    """Этап фильтра: проверка найденных видео одного языка."""

    def __init__(
        self,
        cfg: SupplierConfig,
        repo: Repository,
        probe: ProbeFn | None = None,
    ) -> None:
        """Создать этап фильтра.

        Args:
            cfg: Настройки поставщика.
            repo: Репозиторий найденных видео.
            probe: Необязательный загрузчик метаданных, в основном для тестов.
        """
        self._cfg = cfg
        self._repo = repo
        self._probe = probe

    def filter(self, limit: int, deadline: float | None = None) -> FilterResult:
        """Проверить не более ``limit`` найденных видео языка.

        Args:
            limit: Максимум видео, которые можно проверить за прогон.
            deadline: Момент ``time.monotonic()``, после которого проверка
                прекращается; непроверенное остаётся в ``found``.

        Returns:
            Одобренные видео и счётчики отказов и сбоев.
        """
        if limit <= 0:
            return FilterResult()
        videos = self._repo.list_videos(STATUS_FOUND, language=self._cfg.language, limit=limit)
        if not videos:
            return FilterResult()
        return filter_videos(
            self._cfg,
            videos,
            self._repo.decided_video_ids(),
            self._repo.used_authors(),
            self._repo,
            probe=self._probe,
            deadline=deadline,
        )
