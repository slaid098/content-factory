"""Cross-process lock files: names, directories and exclusive ownership."""

from __future__ import annotations

from pathlib import Path

from content_factory.db.lock import (
    SOURCE_IMPORT_LOCK,
    UNIQ_LOCK,
    lock_path,
    try_acquire,
)


def test_lock_path_creates_the_directory_and_uses_the_name(tmp_path: Path) -> None:
    path = lock_path(tmp_path / "db", SOURCE_IMPORT_LOCK)

    assert path == tmp_path / "db" / "source-import.lock"
    assert path.parent.is_dir()


def test_source_import_lock_is_exclusive(tmp_path: Path) -> None:
    path = lock_path(tmp_path, SOURCE_IMPORT_LOCK)

    first = try_acquire(path)
    assert first is not None
    try:
        assert try_acquire(path) is None
    finally:
        first.release()

    second = try_acquire(path)
    assert second is not None
    second.release()


def test_source_import_and_uniq_locks_are_independent(tmp_path: Path) -> None:
    source = try_acquire(lock_path(tmp_path, SOURCE_IMPORT_LOCK))
    assert source is not None
    try:
        uniq = try_acquire(lock_path(tmp_path, UNIQ_LOCK))
        assert uniq is not None
        uniq.release()
    finally:
        source.release()
