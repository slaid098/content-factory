"""Reading, listing and pruning incident directories without following links."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from loguru import logger
from pydantic import ValidationError

from content_factory.schemas.incidents.store import IncidentMeta, StoredIncident
from content_factory.services.incidents.storage import (
    META_FILENAME,
    SCREENSHOT_PREFIX,
    TMP_META_FILENAME,
    to_utc,
)

DATE_DIR_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
INCIDENT_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{12}Z-[0-9a-f]{8}$")
_BROKEN_GRACE = timedelta(days=1)
_ALLOWED_FILES = frozenset({META_FILENAME, TMP_META_FILENAME})


@dataclass(frozen=True, slots=True)
class _Entry:
    """One incident directory found by the scanner."""

    path: Path
    incident_id: str
    date_value: date
    date_dir: Path
    meta: IncidentMeta | None
    screenshot_path: Path | None
    created_at: datetime | None


def iter_entries(root: Path) -> list[_Entry]:
    """Return every well-shaped incident directory under ``root``.

    Date directories and incident ids must match the fixed patterns; symlinks
    and other names are ignored. An unreadable ``meta.json`` produces an
    entry with ``meta=None`` so retention can keep it for its one-day grace.
    """
    if root.is_symlink() or not root.is_dir():
        return []
    entries: list[_Entry] = []
    try:
        date_dirs = sorted(root.iterdir())
    except OSError as ex:
        logger.bind(path=str(root), error_type=type(ex).__name__).warning(
            "Не удалось прочитать каталог инцидентов"
        )
        return []
    for date_dir in date_dirs:
        date_value = _date_value(date_dir)
        if date_value is None:
            continue
        try:
            children = sorted(date_dir.iterdir())
        except OSError as ex:
            logger.bind(path=str(date_dir), error_type=type(ex).__name__).warning(
                "Не удалось прочитать дата-каталог инцидентов"
            )
            continue
        for item in children:
            if not _incident_directory(item):
                continue
            entries.append(_load_entry(item, date_value))
    return entries


def count_incidents(root: Path) -> int:
    """Return the number of readable incidents under ``root``."""
    return sum(1 for entry in iter_entries(root) if entry.meta is not None)


def list_stored(
    root: Path,
    *,
    since: datetime | None = None,
    limit: int | None = None,
) -> list[StoredIncident]:
    """Return readable incidents newest first, optionally filtered by age."""
    entries = [entry for entry in iter_entries(root) if entry.meta is not None]
    if since is not None:
        cutoff = to_utc(since)
        entries = [
            entry
            for entry in entries
            if entry.created_at is not None and entry.created_at >= cutoff
        ]
    entries.sort(key=_sort_key, reverse=True)
    if limit is not None:
        entries = entries[: max(0, limit)]
    return [
        StoredIncident(
            path=entry.path,
            meta=entry.meta,
            screenshot_path=entry.screenshot_path,
        )
        for entry in entries
        if entry.meta is not None
    ]


def find_stored(root: Path, incident_id: str) -> StoredIncident | None:
    """Return one incident by id, or ``None`` when it is absent or unreadable."""
    if INCIDENT_ID_RE.fullmatch(incident_id) is None:
        return None
    date_dir = root / f"{incident_id[0:4]}-{incident_id[4:6]}-{incident_id[6:8]}"
    if date_dir.is_symlink() or not date_dir.is_dir():
        return None
    target = date_dir / incident_id
    if target.is_symlink() or not target.is_dir():
        return None
    try:
        date_value = date.fromisoformat(date_dir.name)
    except ValueError:
        return None
    entry = _load_entry(target, date_value)
    if entry.meta is None:
        return None
    return StoredIncident(
        path=entry.path,
        meta=entry.meta,
        screenshot_path=entry.screenshot_path,
    )


def prune_root(
    root: Path,
    *,
    now: datetime,
    retention_days: int,
    max_incidents: int,
) -> int:
    """Delete expired incidents, then the oldest above the limit.

    A directory with an unreadable ``meta.json`` survives one day from its
    date directory. A directory holding any foreign entry or symlink is never
    deleted. Empty date directories are removed after the pass.
    """
    moment = to_utc(now)
    cutoff = moment - timedelta(days=retention_days)
    remaining: list[_Entry] = []
    deleted = 0
    for entry in iter_entries(root):
        if entry.meta is None:
            grace_end = datetime.combine(entry.date_value, time.min, tzinfo=UTC) + _BROKEN_GRACE
            if moment >= grace_end and _delete_entry(entry.path):
                deleted += 1
            continue
        if entry.created_at is not None and entry.created_at < cutoff:
            if _delete_entry(entry.path):
                deleted += 1
            continue
        remaining.append(entry)
    remaining.sort(key=_sort_key, reverse=True)
    for entry in remaining[max(0, max_incidents) :]:
        if _delete_entry(entry.path):
            deleted += 1
    _remove_empty_date_dirs(root)
    return deleted


def _load_entry(path: Path, date_value: date) -> _Entry:
    """Parse one incident directory; a broken record keeps its location."""
    meta = _read_meta(path)
    screenshot = _screenshot_path(path, meta)
    created_at = None if meta is None else to_utc(meta.created_at)
    return _Entry(
        path=path,
        incident_id=path.name,
        date_value=date_value,
        date_dir=path.parent,
        meta=meta,
        screenshot_path=screenshot,
        created_at=created_at,
    )


def _read_meta(path: Path) -> IncidentMeta | None:
    """Read ``meta.json`` without following a symlink or trusting its fields."""
    meta_path = path / META_FILENAME
    if meta_path.is_symlink() or not meta_path.is_file():
        return None
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    try:
        return IncidentMeta.model_validate(raw)
    except ValidationError:
        return None


def _screenshot_path(path: Path, meta: IncidentMeta | None) -> Path | None:
    """Return the screenshot file only when its name is ours and it is a file."""
    if meta is None or not meta.screenshot:
        return None
    name = meta.screenshot
    if Path(name).name != name or not name.startswith(SCREENSHOT_PREFIX):
        return None
    candidate = path / name
    if candidate.is_symlink() or not candidate.is_file():
        return None
    return candidate


def _date_value(date_dir: Path) -> date | None:
    """Return the date of a matching date directory, or ``None``."""
    if date_dir.is_symlink() or not date_dir.is_dir():
        return None
    if DATE_DIR_RE.fullmatch(date_dir.name) is None:
        return None
    try:
        return date.fromisoformat(date_dir.name)
    except ValueError:
        return None


def _incident_directory(path: Path) -> bool:
    """Return whether ``path`` is a real directory with a well-formed id."""
    if path.is_symlink() or not path.is_dir():
        return False
    return INCIDENT_ID_RE.fullmatch(path.name) is not None


def _delete_entry(path: Path) -> bool:
    """Delete one incident directory only when every entry belongs to us."""
    try:
        children = list(path.iterdir())
    except OSError:
        return False
    if not children:
        return False
    for child in children:
        if child.is_symlink() or not child.is_file():
            return False
        if child.name not in _ALLOWED_FILES and not child.name.startswith(SCREENSHOT_PREFIX):
            return False
    for child in children:
        try:
            child.unlink()
        except OSError:
            return False
    try:
        path.rmdir()
    except OSError:
        return False
    return True


def _remove_empty_date_dirs(root: Path) -> None:
    """Remove date directories that stayed empty after the pass."""
    try:
        children = list(root.iterdir())
    except OSError as ex:
        logger.bind(path=str(root), error_type=type(ex).__name__).warning(
            "Не удалось прочитать каталог инцидентов для уборки"
        )
        return
    for child in children:
        if _date_value(child) is None:
            continue
        try:
            child.rmdir()
        except OSError as ex:
            logger.bind(path=str(child), error_type=type(ex).__name__).debug(
                "Дата-каталог инцидентов не пуст, оставлен"
            )


def _sort_key(entry: _Entry) -> tuple[datetime, str]:
    """Sort incidents by their creation time, then by sortable id."""
    created = entry.created_at or datetime.min.replace(tzinfo=UTC)
    return created, entry.incident_id


__all__ = [
    "DATE_DIR_RE",
    "INCIDENT_ID_RE",
    "count_incidents",
    "find_stored",
    "iter_entries",
    "list_stored",
    "prune_root",
]
