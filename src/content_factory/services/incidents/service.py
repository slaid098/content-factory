"""Public door of the incident capsule: record, list, read and prune.

Every function is best-effort: a broken storage root, a permission error or a
full disk is logged and never replaces the outcome of the window that produced
the incident. Telegram is never contacted from here.
"""

from __future__ import annotations

import traceback as traceback_module
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loguru import logger

from content_factory.config.settings import Settings, get_settings
from content_factory.constants import INCIDENTS_DIR
from content_factory.schemas.incidents.store import StoredIncident
from content_factory.services.incidents import scan, storage

MAX_INCIDENTS = 2000


def record_incident(
    *,
    error: BaseException | str,
    error_class: str,
    profile_id: str | None = None,
    screenshot: bytes | None = None,
    url: str | None = None,
    title: str | None = None,
    metadata: dict[str, Any] | None = None,
    probe: dict[str, Any] | None = None,
    query_id: str | None = None,
    cycle_id: int | None = None,
    settings: Settings | None = None,
) -> str | None:
    """Store one browser incident and return its id, or ``None`` on failure.

    Args:
        error: Original exception or a short reason for a non-exception stop.
        error_class: Stable kind such as ``feed_unavailable`` or ``captcha``.
        profile_id: BitBrowser profile that was open during the failure.
        screenshot: Raw image bytes; unsupported or oversized images are
            dropped while ``meta.json`` is still written.
        url: Current page URL, when the session could provide it.
        title: Current page title, when the session could provide it.
        metadata: Extra JSON-serializable facts, limited to 64 KiB.
        probe: Fixed read-only page probe of the same incident, stored in its
            own top-level field.
        query_id: Journal key of the query that produced the incident.
        cycle_id: Cycle of the same query.
        settings: Service settings; the process settings without it.

    Returns:
        The incident id, or ``None`` when storage is unavailable.
    """
    try:
        resolved = settings if settings is not None else get_settings()
        root = storage.incidents_root(resolved)
        if root is None:
            logger.bind(path=_configured_root(resolved)).warning(
                "Каталог инцидентов указывает на небезопасный корень: запись пропущена"
            )
            return None
        moment = _utcnow()
        _evict_for_new_record(root, resolved, moment)
        message = storage.truncate_text(str(error)) or ""
        traceback_text = None
        if isinstance(error, BaseException):
            formatted = "".join(traceback_module.format_exception(error))
            traceback_text = storage.truncate_text(formatted)
        return storage.save_incident(
            root,
            created_at=moment,
            error_class=storage.truncate_text(error_class) or "",
            error_message=message,
            traceback_text=traceback_text,
            profile_id=storage.truncate_text(profile_id),
            url=storage.truncate_text(url),
            title=storage.truncate_text(title),
            metadata=metadata,
            probe=probe,
            screenshot=screenshot,
            query_id=storage.truncate_text(query_id),
            cycle_id=cycle_id,
        )
    except Exception as ex:
        logger.bind(error_type=type(ex).__name__).warning(
            "Не удалось сохранить инцидент браузера: {}", ex
        )
        return None


def prune_incidents(
    now: datetime | None = None,
    max_incidents: int = MAX_INCIDENTS,
    settings: Settings | None = None,
) -> int:
    """Delete expired incidents and the oldest above the limit.

    Args:
        now: Current aware UTC moment; ``datetime.now(UTC)`` without it.
        max_incidents: Maximum number of readable incidents to keep.
        settings: Service settings; the process settings without it.

    Returns:
        Number of deleted incident directories; 0 for an absent or unsafe
        root.
    """
    try:
        resolved = settings if settings is not None else get_settings()
        root = storage.incidents_root(resolved)
        if root is None:
            logger.bind(path=_configured_root(resolved)).warning(
                "Каталог инцидентов указывает на небезопасный корень: уборка пропущена"
            )
            return 0
        if not root.is_dir():
            return 0
        return scan.prune_root(
            root,
            now=now or _utcnow(),
            retention_days=resolved.incidents_retention_days,
            max_incidents=max_incidents,
        )
    except Exception as ex:
        logger.bind(error_type=type(ex).__name__).warning("Не удалось почистить инциденты: {}", ex)
        return 0


def list_incidents(
    *,
    since: datetime | None = None,
    limit: int | None = None,
    settings: Settings | None = None,
) -> list[StoredIncident]:
    """Return readable incidents newest first, optionally filtered by age.

    Args:
        since: Keep incidents created at or after this moment.
        limit: Maximum number of records to return.
        settings: Service settings; the process settings without it.

    Returns:
        Stored incidents; an absent or unsafe root gives an empty list.
    """
    try:
        resolved = settings if settings is not None else get_settings()
        root = _readable_root(resolved)
        if root is None:
            return []
        return scan.list_stored(root, since=since, limit=limit)
    except Exception as ex:
        logger.bind(error_type=type(ex).__name__).warning(
            "Не удалось прочитать список инцидентов: {}", ex
        )
        return []


def get_incident(
    incident_id: str,
    *,
    settings: Settings | None = None,
) -> StoredIncident | None:
    """Return one incident by id, or ``None`` when it cannot be read.

    Args:
        incident_id: Sortable id such as ``20260101T120000000000Z-abcdef12``.
        settings: Service settings; the process settings without it.

    Returns:
        The stored incident, or ``None`` for an unknown or unreadable id.
    """
    try:
        resolved = settings if settings is not None else get_settings()
        root = _readable_root(resolved)
        if root is None:
            return None
        return scan.find_stored(root, incident_id)
    except Exception as ex:
        logger.bind(error_type=type(ex).__name__).warning(
            "Не удалось прочитать инцидент {}: {}", incident_id, ex
        )
        return None


def _evict_for_new_record(root: Path, settings: Settings, now: datetime) -> None:
    """Free one slot before a write when the limit is already reached."""
    if scan.count_incidents(root) < MAX_INCIDENTS:
        return
    prune_incidents(now=now, max_incidents=MAX_INCIDENTS - 1, settings=settings)


def _readable_root(settings: Settings) -> Path | None:
    """Return a safe existing root for read-only operations."""
    root = storage.incidents_root(settings)
    if root is None:
        logger.bind(path=_configured_root(settings)).warning(
            "Каталог инцидентов указывает на небезопасный корень: чтение пропущено"
        )
        return None
    if not root.is_dir():
        return None
    return root


def _configured_root(settings: Settings) -> str:
    """Return the configured root for a warning without touching the disk."""
    root = settings.incidents_data_dir or settings.data_dir / INCIDENTS_DIR
    return str(root)


def _utcnow() -> datetime:
    """Return the current aware UTC moment."""
    return datetime.now(UTC)


__all__ = [
    "MAX_INCIDENTS",
    "get_incident",
    "list_incidents",
    "prune_incidents",
    "record_incident",
]
