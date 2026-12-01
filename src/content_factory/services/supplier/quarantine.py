"""Карантин отклонённых файлов поставщика: путь хранения и уборка по возрасту."""

from __future__ import annotations

import errno
from pathlib import Path

from loguru import logger

_QUARANTINE_DIR = "quarantine"
_QUARANTINE_SUPPLIER = "supplier"
QUARANTINE_MAX_AGE_SECONDS = 3 * 86400


def quarantine_root(db_path: Path) -> Path:
    """Вернуть корень карантина поставщика рядом с каталогом данных."""
    return db_path.parent.parent / _QUARANTINE_DIR / _QUARANTINE_SUPPLIER


def quarantine_path(db_path: Path, language: str, name: str) -> Path:
    """Вернуть путь карантина для файла языка без каталогов в имени."""
    return quarantine_root(db_path) / language / Path(name).name


def sweep_quarantine(
    db_path: Path,
    *,
    now: float,
    max_age_seconds: float,
) -> tuple[int, int]:
    """Удалить файлы карантина старше срока и опустевшие каталоги.

    Обход рекурсивный: в карантине могут лежать вложенные каталоги. Ошибка
    доступа к отдельному файлу или каталогу логируется и не прерывает уборку,
    поэтому один занятый файл не держит остальные. Отсутствующий карантин не
    создаётся.

    Args:
        db_path: Путь к рабочей базе; карантин лежит рядом с её каталогом.
        now: Текущий момент в секундах ``time.time()``.
        max_age_seconds: Минимальный возраст файла для удаления включительно.

    Returns:
        Число удалённых файлов и их суммарный размер в байтах.
    """
    root = quarantine_root(db_path)
    if not root.is_dir():
        return 0, 0

    files, directories = _collect_entries(root)
    removed = 0
    freed = 0
    for path in files:
        size = _remove_stale_file(path, now=now, max_age_seconds=max_age_seconds)
        if size is None:
            continue
        removed += 1
        freed += size
    for directory in reversed(directories):
        if directory != root:
            _remove_empty_directory(directory)
    return removed, freed


def _collect_entries(root: Path) -> tuple[list[Path], list[Path]]:
    """Собрать файлы и каталоги карантина, пропуская нечитаемые места."""
    files: list[Path] = []
    directories: list[Path] = []
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            entries = list(directory.iterdir())
        except OSError as ex:
            logger.bind(
                path=str(directory),
                error=ex,
                error_type=type(ex).__name__,
            ).warning("Не удалось прочитать каталог карантина {}", directory)
            continue
        directories.append(directory)
        for entry in entries:
            if entry.is_dir():
                pending.append(entry)
            else:
                files.append(entry)
    return files, directories


def _remove_stale_file(path: Path, *, now: float, max_age_seconds: float) -> int | None:
    """Удалить файл не моложе срока и вернуть его размер; иначе ``None``."""
    try:
        stat = path.stat()
        if now - stat.st_mtime < max_age_seconds:
            return None
        path.unlink(missing_ok=True)
    except FileNotFoundError:
        return None
    except OSError as ex:
        logger.bind(
            path=str(path),
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось удалить файл карантина {}", path)
        return None
    return stat.st_size


def _remove_empty_directory(directory: Path) -> None:
    """Удалить опустевший каталог карантина, не тревожа непустые."""
    try:
        directory.rmdir()
    except FileNotFoundError:
        return
    except OSError as ex:
        if ex.errno in (errno.ENOTEMPTY, errno.EEXIST):
            return
        logger.bind(
            path=str(directory),
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось удалить каталог карантина {}", directory)
