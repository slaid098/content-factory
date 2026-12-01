"""One language query cycle: seed, journal pick, generation and attempts.

The language file is only a seed. The journal decides which queries run, the
generator tops a short journal up, and the resulting attempts and funnel are
logged per query. The production loop only calls these functions between
pipeline runs.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from content_factory.config.settings import QueryGeneratorSettings
from content_factory.exceptions.supplier import LlmError
from content_factory.schemas.supplier.query import QueryStat
from content_factory.schemas.supplier.search import QuerySpec
from content_factory.services.supplier.queries import read_language_queries
from content_factory.services.supplier.query_journal import (
    pick_queries,
    query_stats,
    recent_queries,
    record_attempts,
    refresh_states,
    sync_seed_queries,
)
from content_factory.services.supplier.querygen import generate_queries, validate_queries

_RECENT_LIMIT = 50


def language_queries(
    language: str,
    *,
    queries_dir: Path,
    db_path: Path,
    limit: int,
    settings: QueryGeneratorSettings,
) -> list[QuerySpec]:
    """Sync the seed, refresh states and top the journal up from the model.

    Args:
        language: Language code of the queries.
        queries_dir: Directory with the ``<language>.txt`` seed.
        db_path: Path to the operational database.
        limit: Queries per session.
        settings: Generator and journal policy.

    Returns:
        Queries in selection order, ready for the finder.

    Raises:
        SupplierError: The journal cannot be read or written.
    """
    if limit <= 0:
        return []
    now = datetime.now(UTC)
    sync_seed_queries(
        db_path,
        language,
        read_language_queries(queries_dir, language),
        now,
    )
    refresh_states(
        db_path,
        language,
        now,
        cooldown_days=settings.cooldown_days,
        retire_after=settings.retire_after,
    )
    picked = pick_queries(db_path, language, limit, now)
    if len(picked) < limit:
        picked = _top_up_queries(language, db_path, limit, settings)
    source = queries_dir / f"{language}.txt"
    return [QuerySpec(query=value, language=language, source=source) for value in picked]


def record_run_attempts(
    db_path: Path,
    language: str,
    queries: Sequence[QuerySpec],
    queries_run: int,
) -> None:
    """Mark the first executed queries of the run as attempted.

    Args:
        db_path: Path to the operational database.
        language: Language code of the queries.
        queries: The portion that the finder received.
        queries_run: How many of its queries the finder actually ran.

    Raises:
        SupplierError: The journal cannot be written.
    """
    if queries_run <= 0:
        return
    record_attempts(
        db_path,
        language,
        [item.query for item in queries[:queries_run]],
        datetime.now(UTC),
    )


def log_query_stats(db_path: Path, language: str) -> None:
    """Log one line per journal query with its funnel and score.

    Args:
        db_path: Path to the operational database.
        language: Language code of the queries.

    Raises:
        SupplierError: The journal cannot be read.
    """
    for item in query_stats(db_path, language):
        _log_stat(language, item)


def _log_stat(language: str, item: QueryStat) -> None:
    """Bind one query statistic to the log record."""
    logger.bind(
        language=language,
        query=item.query,
        status=item.status,
        attempts=item.attempts,
        found=item.found,
        approved=item.approved,
        downloaded=item.downloaded,
        score=item.score,
    ).info(
        "Запрос «{}»: статус {}, попыток {}, найдено {}, одобрено {}, скачано {}, score {:.3f}",
        item.query,
        item.status,
        item.attempts,
        item.found,
        item.approved,
        item.downloaded,
        item.score,
    )


def _top_up_queries(
    language: str,
    db_path: Path,
    limit: int,
    settings: QueryGeneratorSettings,
) -> list[str]:
    """Generate and validate queries when the journal cannot fill a session."""
    now = datetime.now(UTC)
    if settings.api_key is None:
        logger.bind(language=language).warning(
            "OPENAI_API_KEY не задан: генерация запросов для {} пропущена",
            language,
        )
        return pick_queries(db_path, language, limit, now)
    stats = query_stats(db_path, language)
    recent = recent_queries(db_path, language, _RECENT_LIMIT)
    try:
        candidates = generate_queries(language, max(10, limit * 2), recent, stats, settings)
        accepted = validate_queries(language, candidates, recent, settings)
    except LlmError as ex:
        logger.bind(language=language, error=ex, error_type=type(ex).__name__).warning(
            "Не удалось сгенерировать запросы для {}: сессия продолжит на сидах",
            language,
        )
        return pick_queries(db_path, language, limit, now)
    if accepted:
        sync_seed_queries(db_path, language, accepted, datetime.now(UTC))
    return pick_queries(db_path, language, limit, datetime.now(UTC))


__all__ = ["language_queries", "log_query_stats", "record_run_attempts"]
