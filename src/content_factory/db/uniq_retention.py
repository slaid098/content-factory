"""Retention of uniq quality attempts and their scratch directories.

Only terminal attempt rows and old attempt scratch directories of a terminal
copy are removed. An active claim or QC row keeps its attempt records and
directories, and accepted stock or published copy artifacts are never touched.
The cleanup runs at most once a day through the same
``runtime_state.last_cleanup_at`` stamp as the supplier cleanup.
"""

from __future__ import annotations

import shutil
import stat
from datetime import datetime, timedelta
from pathlib import Path

from loguru import logger

from content_factory.config.settings import load_generator_settings
from content_factory.db import retention as common
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import ConfigError
from content_factory.schemas.database.port import Connection

ATTEMPT_TTL_DAYS = 7
BATCH = 500
MAX_BATCHES = 20

_ACTIVE_STATUSES = ("pending", "running", "retry")

_OLD_ATTEMPTS = """
DELETE FROM uniq_attempts
WHERE (profile_id, source_path, copy_index, attempt) IN (
    SELECT a.profile_id, a.source_path, a.copy_index, a.attempt
    FROM uniq_attempts AS a
    WHERE a.created_at < ?
      AND a.status NOT IN (?, ?, ?)
      AND NOT EXISTS (
          SELECT 1 FROM uniq_claims AS c
          WHERE c.profile_id = a.profile_id
            AND c.source_path = a.source_path
            AND c.copy_index = a.copy_index
            AND c.status IN ('running', 'retry')
      )
      AND NOT EXISTS (
          SELECT 1 FROM uniq_qc AS q
          WHERE q.profile_id = a.profile_id
            AND q.source_path = a.source_path
            AND q.copy_index = a.copy_index
            AND q.status IN (?, ?, ?)
      )
      AND NOT EXISTS (
          SELECT 1 FROM uniq_claims AS c
          WHERE c.profile_id = a.profile_id
            AND c.source_path = a.source_path
            AND c.copy_index = a.copy_index
            AND c.status = 'completed'
            AND NOT EXISTS (
                SELECT 1 FROM uniq_qc AS q
                WHERE q.profile_id = a.profile_id
                  AND q.source_path = a.source_path
                  AND q.copy_index = a.copy_index
            )
      )
    LIMIT ?
)
"""

_ACTIVE_PATHS = """
SELECT c.attempt_dir, c.previous_attempt_dir, c.published_path,
       c.published_result_path, q.status AS qc_status
FROM uniq_claims AS c
LEFT JOIN uniq_qc AS q
  ON q.profile_id = c.profile_id
 AND q.source_path = c.source_path
 AND q.copy_index = c.copy_index
WHERE c.status IN ('running', 'retry')
   OR (
       c.status = 'completed'
       AND (
           q.status IS NULL
           OR q.status IN ('pending', 'running', 'retry')
       )
   )
"""


def cleanup_if_due(
    db_path: Path,
    now: datetime,
    *,
    work_dir: Path | None = None,
) -> int:
    """Run the uniq cleanup when the last daily cleanup is at least 24 hours old.

    Args:
        db_path: Path to the operational database.
        now: Current aware UTC moment.
        work_dir: Optional uniq work root; by default the configured setting.

    Returns:
        Number of deleted rows and directories; ``0`` when not due.
    """
    return common.cleanup_if_due(
        db_path,
        now,
        cleanup_fn=_runner(work_dir),
        error_type=DatabaseError,
    )


def cleanup_safely(
    db_path: Path,
    now: datetime,
    *,
    work_dir: Path | None = None,
) -> int:
    """Run :func:`cleanup_if_due`, turning a failure into zero."""
    return common.cleanup_safely(
        lambda: cleanup_if_due(db_path, now, work_dir=work_dir),
        caught=(DatabaseError,),
        failure_message="Уборка записей и каталогов uniq не удалась, работа продолжается",
    )


def cleanup(
    db_path: Path,
    now: datetime,
    *,
    work_dir: Path | None = None,
) -> int:
    """Delete every old terminal attempt row and directory.

    Args:
        db_path: Path to the operational database.
        now: Current aware UTC moment.
        work_dir: Optional uniq work root; by default the configured setting.

    Returns:
        Number of deleted rows and directories.
    """
    return common.cleanup(
        db_path,
        now,
        cleanup_fn=_runner(work_dir),
        error_type=DatabaseError,
    )


def cleanup_in_transaction(
    connection: Connection,
    now: datetime,
    *,
    work_dir: Path | None = None,
) -> int:
    """Delete old terminal uniq attempts inside an existing transaction."""
    return _cleanup(connection, common.as_utc(now), work_dir=_resolve_work_dir(work_dir))


def _runner(work_dir: Path | None) -> common.CleanupFn:
    """Bind the uniq work directory for the shared retention scaffold."""

    def run(connection: Connection, moment: datetime) -> int:
        return _cleanup(connection, moment, work_dir=_resolve_work_dir(work_dir))

    return run


def _cleanup(connection: Connection, now: datetime, *, work_dir: Path | None) -> int:
    """Delete old terminal rows and scratch directories inside a transaction."""
    cutoff = (now - timedelta(days=ATTEMPT_TTL_DAYS)).isoformat()
    deleted = 0
    for _ in range(MAX_BATCHES):
        affected = connection.execute(
            _OLD_ATTEMPTS,
            (cutoff, *_ACTIVE_STATUSES, *_ACTIVE_STATUSES, BATCH),
        ).rowcount
        if affected <= 0:
            break
        deleted += affected
        if affected < BATCH:
            break
    if work_dir is not None:
        deleted += _cleanup_directories(
            connection,
            work_dir,
            cutoff_ts=(now - timedelta(days=ATTEMPT_TTL_DAYS)).timestamp(),
        )
    return deleted


def _cleanup_directories(
    connection: Connection,
    work_dir: Path,
    *,
    cutoff_ts: float,
) -> int:
    """Remove old terminal ``attempt-N`` directories, skipping active paths."""
    work_path = Path(work_dir)
    if not _is_real_directory(work_path):
        return 0
    attempts_root = work_path / "attempts"
    if not _is_real_directory(attempts_root):
        return 0
    root_resolved = attempts_root.resolve()
    protected = _protected_paths(connection)
    removed = 0
    for file_dir in _child_directories(attempts_root):
        for attempt_dir in _child_directories(file_dir):
            if not attempt_dir.name.startswith("attempt-"):
                continue
            resolved = attempt_dir.resolve()
            if not resolved.is_relative_to(root_resolved):
                logger.bind(path=str(attempt_dir)).warning(
                    "Каталог попытки uniq выходит за корень уборки, пропущен"
                )
                continue
            if resolved in protected:
                continue
            if not _is_old(attempt_dir, cutoff_ts):
                continue
            try:
                _remove_tree(attempt_dir)
            except OSError as ex:
                logger.bind(
                    path=str(attempt_dir),
                    error=ex,
                    error_type=type(ex).__name__,
                ).warning("Не удалось удалить старый каталог попытки uniq: {}", ex)
                continue
            removed += 1
    return removed


def _protected_paths(connection: Connection) -> set[Path]:
    """Return resolved paths of active copies and every published artifact."""
    paths: set[Path] = set()
    rows = connection.execute(_ACTIVE_PATHS).fetchall()
    for row in rows:
        for column in (
            "attempt_dir",
            "previous_attempt_dir",
            "published_path",
            "published_result_path",
        ):
            value = row[column]
            if value:
                _add_with_ancestors(paths, Path(str(value)).resolve())
    # Accepted stock and published copy artifacts are never retention targets.
    published = connection.execute(
        "SELECT published_path, published_result_path FROM uniq_claims "
        "WHERE published_path IS NOT NULL OR published_result_path IS NOT NULL"
    ).fetchall()
    for row in published:
        for column in ("published_path", "published_result_path"):
            value = row[column]
            if value:
                _add_with_ancestors(paths, Path(str(value)).resolve())
    return paths


def _add_with_ancestors(paths: set[Path], path: Path) -> None:
    """Add *path* and all its parent directories to the protected set."""
    for ancestor in (path, *path.parents):
        paths.add(ancestor)


def _is_real_directory(path: Path) -> bool:
    """Return whether *path* is a real directory and not a symlink."""
    try:
        info = path.lstat()
    except OSError:
        return False
    return not stat.S_ISLNK(info.st_mode) and stat.S_ISDIR(info.st_mode)


def _child_directories(root: Path) -> tuple[Path, ...]:
    """Return real subdirectories of *root* in deterministic order, skipping links."""
    try:
        return tuple(sorted(path for path in root.iterdir() if _is_real_directory(path)))
    except OSError as ex:
        logger.bind(path=str(root), error=ex, error_type=type(ex).__name__).warning(
            "Не удалось прочитать каталог попыток uniq: {}",
            ex,
        )
        return ()


def _is_old(path: Path, cutoff_ts: float) -> bool:
    """Return whether a directory was modified before the cutoff."""
    try:
        return path.stat().st_mtime < cutoff_ts
    except OSError:
        return False


def _remove_tree(path: Path) -> None:
    """Remove one attempt directory tree."""
    shutil.rmtree(path)


def _resolve_work_dir(work_dir: Path | None) -> Path | None:
    """Return the configured uniq work directory or the explicit override."""
    if work_dir is not None:
        return Path(work_dir)
    try:
        return load_generator_settings().uniq_work_dir
    except (ConfigError, OSError, ValueError):
        return None


__all__ = [
    "ATTEMPT_TTL_DAYS",
    "BATCH",
    "MAX_BATCHES",
    "cleanup",
    "cleanup_if_due",
    "cleanup_in_transaction",
    "cleanup_safely",
]
