"""Единственный вход капсулы поставщика: производство по плану языков."""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

from loguru import logger

from content_factory.config.settings import (
    QueryGeneratorSettings,
    Settings,
    SupplierSettings,
    build_supplier_config,
    load_query_settings,
)
from content_factory.constants import (
    CONTENT_DIR,
    DB_DIR,
    DB_FILENAME,
    LANGUAGE_CODE_RE,
    QUERIES_DIR,
)
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.config.runtime import RuntimeConfig
from content_factory.schemas.supplier.progress import Budget
from content_factory.schemas.supplier.results import (
    LanguageResult,
    ProduceResult,
    StopReason,
)
from content_factory.services.supplier.collect import collect_window
from content_factory.services.supplier.download_batch import download_batch
from content_factory.services.supplier.filter_batch import filter_batch
from content_factory.services.supplier.mcp import McpClient
from content_factory.services.supplier.pipeline import run_language
from content_factory.services.supplier.query_cycle import (
    language_queries,
    log_query_stats,
    record_run_attempts,
)
from content_factory.services.supplier.repository import Repository

_SEED_QUERIES_DIR = Path(__file__).parent / "queries"
_STOP_PLAN = frozenset({StopReason.CAPTCHA, StopReason.DURATION_EXCEEDED})
_STALE_TMP_SECONDS = 24 * 60 * 60
_GENERAL_NICHE = "general"


def produce(
    plan: Mapping[str, int],
    *,
    runtime: RuntimeConfig,
    settings: Settings,
    supplier_settings: SupplierSettings,
) -> ProduceResult:
    """Произвести видео по плану языков за один проход.

    BitBrowser открывается один раз на весь план, языки идут последовательно.
    Цель языка — уже скачанное этим языком плюс его доля плана, поэтому
    удаление файлов партнёром не мешает добору.

    Args:
        plan: Сколько новых видео скачать для каждого языка.
        runtime: Лимиты запуска из ``app_data/config/config.yaml``.
        settings: Общие настройки сервиса с корнем данных.
        supplier_settings: Настройки поставщика из окружения.

    Returns:
        Счётчики по языкам, общий итог и причина остановки.

    Raises:
        SupplierError: BitBrowser или профиль недоступны, либо каталог данных
            нельзя подготовить.
        ConfigError: Настройки прокси или генератора запросов некорректны.
    """
    query_settings = load_query_settings()
    batches = {language: amount for language, amount in plan.items() if amount > 0}
    if not batches:
        return ProduceResult({}, 0, StopReason.ENOUGH_STOCK)

    _validate_languages(batches)
    content_dir, queries_dir, db_path = _prepare_paths(settings.data_dir, batches)
    profile_id = supplier_settings.profile_id.strip()
    if not profile_id:
        raise SupplierError("SUPPLIER_PROFILE_ID не задан: укажите ID профиля BitBrowser")

    repo = Repository(db_path)
    # Лимит запросов сессии общий на прогон: каждый батч и каждый язык
    # расходуют его, поэтому search.max_queries остаётся верхней границей.
    budget = Budget(
        queries=min(runtime.search.max_queries, runtime.session.queries),
        filters=runtime.filter.max,
    )
    deadline = time.monotonic() + min(runtime.run.max_duration, runtime.session.duration)
    mcp = McpClient(
        supplier_settings.mcp_url.strip().rstrip("/"),
        timeout=supplier_settings.mcp_timeout,
    )
    opened = False

    try:
        mcp.open_profile(profile_id, headless=supplier_settings.headless)
        opened = True
        produced, results = _run_languages(
            batches,
            repo=repo,
            mcp=mcp,
            budget=budget,
            deadline=deadline,
            content_dir=content_dir,
            queries_dir=queries_dir,
            db_path=db_path,
            runtime=runtime,
            supplier_settings=supplier_settings,
            query_settings=query_settings,
        )
    finally:
        if opened and supplier_settings.close_profile_after_crawl:
            try:
                mcp.close_profile(profile_id)
            except Exception as ex:
                logger.bind(error=ex, error_type=type(ex).__name__).warning(
                    "Не удалось закрыть профиль BitBrowser"
                )

    return _result(produced, results, sum(batches.values()))


def _validate_languages(languages: Mapping[str, int]) -> None:
    """Reject language codes that cannot be used as path components."""
    for language in languages:
        if LANGUAGE_CODE_RE.fullmatch(language) is None:
            raise SupplierError(f"недопустимый код языка: {language!r}")


def _prepare_paths(data_dir: Path, languages: Mapping[str, int]) -> tuple[Path, Path, Path]:
    """Создать каталоги ниши general и сиды запросов, вернуть рабочие пути."""
    content_dir = data_dir / CONTENT_DIR
    queries_dir = data_dir / QUERIES_DIR
    db_path = data_dir / DB_DIR / DB_FILENAME
    for language in languages:
        _seed_queries(queries_dir, language)
        language_dir = content_dir / _GENERAL_NICHE / language
        _ensure_directory(language_dir)
        _sweep_stale_tmp(language_dir)
    _sweep_stale_tmp(queries_dir)
    return content_dir, queries_dir, db_path


def _run_languages(
    batches: Mapping[str, int],
    *,
    repo: Repository,
    mcp: McpClient,
    budget: Budget,
    deadline: float,
    content_dir: Path,
    queries_dir: Path,
    db_path: Path,
    runtime: RuntimeConfig,
    supplier_settings: SupplierSettings,
    query_settings: QueryGeneratorSettings,
) -> tuple[dict[str, int], list[LanguageResult]]:
    """Пройти языки по порядку, пока не кончится план, время или капча."""
    produced: dict[str, int] = dict.fromkeys(batches, 0)
    results: list[LanguageResult] = []

    for position, (language, amount) in enumerate(batches.items()):
        if time.monotonic() >= deadline:
            results.append(LanguageResult(0, StopReason.DURATION_EXCEEDED))
            break

        result = _run_one_language(
            language,
            amount,
            repo=repo,
            mcp=mcp,
            budget=budget,
            deadline=deadline,
            content_dir=content_dir,
            queries_dir=queries_dir,
            db_path=db_path,
            runtime=runtime,
            supplier_settings=supplier_settings,
            query_settings=query_settings,
        )
        produced[language] = result.downloaded
        results.append(result)
        logger.bind(language=language, stop_reason=result.stop_reason.value).info(
            "Язык {}: скачано {} из {}, причина {}",
            language,
            result.downloaded,
            amount,
            result.stop_reason.value,
        )

        if result.stop_reason in _STOP_PLAN:
            break
        if position < len(batches) - 1:
            _pause_between(runtime.run.pause_between_languages, deadline)

    return produced, results


def _run_one_language(
    language: str,
    amount: int,
    *,
    repo: Repository,
    mcp: McpClient,
    budget: Budget,
    deadline: float,
    content_dir: Path,
    queries_dir: Path,
    db_path: Path,
    runtime: RuntimeConfig,
    supplier_settings: SupplierSettings,
    query_settings: QueryGeneratorSettings,
) -> LanguageResult:
    """Run the journal, finder and attempts of one language."""
    cfg = build_supplier_config(
        supplier_settings,
        runtime,
        db_path=db_path,
        content_dir=content_dir / _GENERAL_NICHE / language,
        language=language,
    )
    queries = language_queries(
        language,
        queries_dir=queries_dir,
        db_path=db_path,
        limit=cfg.session_queries,
        settings=query_settings,
    )
    if not queries:
        logger.bind(language=language).warning("Для языка {} нет поисковых запросов", language)

    target = repo.downloaded_count(language) + amount
    result = run_language(
        cfg,
        repo=repo,
        mcp=mcp,
        queries=queries,
        target=target,
        budget=budget,
        deadline=deadline,
        no_queries=not queries,
    )
    record_run_attempts(db_path, language, queries, result.queries_run)
    log_query_stats(db_path, language)
    return result


def _copy_without_overwrite(source: Path, destination: Path) -> None:
    """Copy a file only when the destination does not exist."""
    try:
        writer = destination.open("xb")
    except FileExistsError:
        return
    completed = False
    try:
        with writer, source.open("rb") as reader:
            shutil.copyfileobj(reader, writer)
        completed = True
    finally:
        if not completed:
            with suppress(OSError):
                destination.unlink(missing_ok=True)


def _seed_queries(queries_dir: Path, language: str) -> None:
    """Скопировать сид запросов, не перезаписывая существующий файл.

    На файловых системах с hard link копия появляется атомарно; иначе файл
    назначения создаётся эксклюзивно и заполняется копированием.
    """
    destination = queries_dir / f"{language}.txt"
    source = _SEED_QUERIES_DIR / f"{language}.txt"
    if destination.exists() or not source.is_file():
        return
    _ensure_directory(queries_dir)
    try:
        descriptor, tmp_name = tempfile.mkstemp(
            prefix=f".{language}.",
            suffix=".tmp",
            dir=queries_dir,
        )
    except OSError as ex:
        raise SupplierError(f"не удалось создать файл запросов {destination}: {ex}") from ex
    try:
        with os.fdopen(descriptor, "wb") as writer, source.open("rb") as reader:
            shutil.copyfileobj(reader, writer)
        try:
            os.link(tmp_name, destination)
        except FileExistsError:
            return
        except OSError:
            # Some filesystems do not support hard links; fall back to an
            # exclusive copy so an existing file is still never overwritten.
            _copy_without_overwrite(Path(tmp_name), destination)
    except OSError as ex:
        raise SupplierError(f"не удалось создать файл запросов {destination}: {ex}") from ex
    finally:
        with suppress(OSError):
            Path(tmp_name).unlink(missing_ok=True)


def _sweep_stale_tmp(directory: Path) -> None:
    """Remove temporary files older than a day from a working directory."""
    now = time.time()
    tmp_dir = directory / ".tmp"
    try:
        candidates = [path for path in directory.glob("*.tmp") if path != tmp_dir]
        candidates.extend(tmp_dir.glob("*"))
    except OSError as ex:
        logger.bind(path=str(directory), error=ex, error_type=type(ex).__name__).warning(
            "Не удалось прочитать временные файлы {}", directory
        )
        return

    for path in candidates:
        try:
            if now - path.stat().st_mtime < _STALE_TMP_SECONDS:
                continue
            path.unlink(missing_ok=True)
        except OSError as ex:
            logger.bind(path=str(path), error=ex, error_type=type(ex).__name__).warning(
                "Не удалось удалить временный файл {}", path
            )


def _ensure_directory(directory: Path) -> None:
    """Create a data directory or raise a supplier error."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as ex:
        raise SupplierError(f"не удалось создать каталог {directory}: {ex}") from ex


def _pause_between(seconds: float, deadline: float) -> None:
    """Wait between languages without crossing the run deadline."""
    if seconds <= 0:
        return
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return
    time.sleep(min(seconds, remaining))


def _result(
    produced: Mapping[str, int],
    results: list[LanguageResult],
    total_plan: int,
) -> ProduceResult:
    """Aggregate language outcomes into one production result."""
    total = sum(produced.values())
    if not results:
        return ProduceResult(
            produced_by_language=dict(produced),
            produced_total=total,
            stop_reason=StopReason.ENOUGH_STOCK,
        )

    reasons = [result.stop_reason for result in results]
    blocked_until: str | None = None

    if StopReason.CAPTCHA in reasons:
        blocked_until = next(
            (
                result.blocked_until
                for result in results
                if result.stop_reason is StopReason.CAPTCHA
            ),
            None,
        )
        reason = StopReason.CAPTCHA
    elif StopReason.DURATION_EXCEEDED in reasons:
        reason = StopReason.DURATION_EXCEEDED
    elif total >= total_plan:
        reason = StopReason.TARGET_REACHED
    elif StopReason.NO_QUERIES in reasons:
        reason = StopReason.NO_QUERIES
    elif all(item is StopReason.NO_PROGRESS for item in reasons):
        reason = StopReason.NO_PROGRESS
    elif StopReason.QUERIES_EXHAUSTED in reasons:
        reason = StopReason.QUERIES_EXHAUSTED
    else:
        reason = StopReason.STOCK_SHORTFALL

    return ProduceResult(
        produced_by_language=dict(produced),
        produced_total=total,
        stop_reason=reason,
        blocked_until=blocked_until,
    )


__all__ = ["collect_window", "download_batch", "filter_batch", "produce"]
