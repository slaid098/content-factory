"""Карантин отклонённых файлов поставщика: путь хранения и уборка по возрасту."""

from __future__ import annotations

import errno
import stat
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

    Симлинки не разыменовываются: корень-симлинк пропускает уборку целиком, а
    ссылки внутри дерева не обходятся и не удаляются, чтобы уборка не вышла
    за пределы карантина и не зациклилась.

    Args:
        db_path: Путь к рабочей базе; карантин лежит рядом с её каталогом.
        now: Текущий момент в секундах ``time.time()``.
        max_age_seconds: Минимальный возраст файла для удаления включительно.

    Returns:
        Число удалённых файлов и их суммарный размер в байтах.
    """
    path_root = quarantine_root(db_path)
    if path_root.is_symlink():
        logger.bind(path=str(path_root)).warning(
            "Карантин {} — симлинк, уборка пропущена",
            path_root,
        )
        return 0, 0
    try:
        root = path_root.resolve(strict=True)
    except FileNotFoundError:
        return 0, 0
    except OSError as ex:
        logger.bind(
            path=str(path_root),
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось открыть карантин {}", path_root)
        return 0, 0
    if not root.is_dir():
        return 0, 0

    files, directories = _collect_entries(root)
    removed = 0
    freed = 0
    for path in files:
        size = _remove_stale_file(
            path,
            root=root,
            now=now,
            max_age_seconds=max_age_seconds,
        )
        if size is None:
            continue
        removed += 1
        freed += size
    for directory in reversed(directories):
        if directory != root:
            _remove_empty_directory(directory)
    return removed, freed


def _collect_entries(root: Path) -> tuple[list[Path], list[Path]]:
    """Собрать файлы и каталоги карантина, не заходя по симлинкам."""
    files: list[Path] = []
    directories: list[Path] = []
    pending = [root]
    while pending:
        directory = pending.pop()
        if directory.is_symlink() or not directory.is_relative_to(root):
            continue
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
            if not entry.is_relative_to(root):
                continue
            try:
                info = entry.lstat()
            except OSError as ex:
                logger.bind(
                    path=str(entry),
                    error=ex,
                    error_type=type(ex).__name__,
                ).warning("Не удалось прочитать {}", entry)
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.append(entry)
            else:
                files.append(entry)
    return files, directories


def _remove_stale_file(
    path: Path,
    *,
    root: Path,
    now: float,
    max_age_seconds: float,
) -> int | None:
    """Удалить обычный файл не моложе срока и вернуть его размер; иначе ``None``."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return None
        if not path.resolve().is_relative_to(root):
            logger.bind(path=str(path), root=str(root)).warning(
                "Файл {} оказался вне карантина",
                path,
            )
            return None
        if now - info.st_mtime < max_age_seconds:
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
    return info.st_size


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
