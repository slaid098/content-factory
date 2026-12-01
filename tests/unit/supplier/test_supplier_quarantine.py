"""Уборка карантина: путь хранения и удаление по возрасту."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from content_factory.services.supplier.quarantine import (
    QUARANTINE_MAX_AGE_SECONDS,
    quarantine_path,
    quarantine_root,
    sweep_quarantine,
)

_NOW = 1_700_000_000.0


def _db_path(tmp_path: Path) -> Path:
    return tmp_path / "app_data" / "db" / "db.sqlite3"


def _file(path: Path, *, age_seconds: float, data: bytes = b"video") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    stamp = _NOW - age_seconds
    os.utime(path, (stamp, stamp))
    return path


def test_quarantine_root_lives_next_to_the_data_directory(tmp_path: Path) -> None:
    db_path = _db_path(tmp_path)

    assert quarantine_root(db_path) == tmp_path / "app_data" / "quarantine" / "supplier"


def test_quarantine_path_drops_directories_from_the_name(tmp_path: Path) -> None:
    db_path = _db_path(tmp_path)

    destination = quarantine_path(db_path, "ru", "../../1.mp4")

    assert destination == quarantine_root(db_path) / "ru" / "1.mp4"


def test_file_older_than_the_limit_is_removed_and_counted(tmp_path: Path) -> None:
    db_path = _db_path(tmp_path)
    path = _file(
        quarantine_path(db_path, "ru", "1.mp4"),
        age_seconds=QUARANTINE_MAX_AGE_SECONDS + 1,
        data=b"12345",
    )

    removed = sweep_quarantine(
        db_path,
        now=_NOW,
        max_age_seconds=QUARANTINE_MAX_AGE_SECONDS,
    )

    assert removed == (1, 5)
    assert not path.exists()


def test_file_younger_than_the_limit_stays(tmp_path: Path) -> None:
    db_path = _db_path(tmp_path)
    path = _file(
        quarantine_path(db_path, "ru", "1.mp4"),
        age_seconds=QUARANTINE_MAX_AGE_SECONDS - 1,
    )

    removed = sweep_quarantine(
        db_path,
        now=_NOW,
        max_age_seconds=QUARANTINE_MAX_AGE_SECONDS,
    )

    assert removed == (0, 0)
    assert path.exists()


def test_file_exactly_at_the_limit_is_removed(tmp_path: Path) -> None:
    db_path = _db_path(tmp_path)
    path = _file(
        quarantine_path(db_path, "ru", "1.mp4"),
        age_seconds=QUARANTINE_MAX_AGE_SECONDS,
    )

    removed = sweep_quarantine(
        db_path,
        now=_NOW,
        max_age_seconds=QUARANTINE_MAX_AGE_SECONDS,
    )

    assert removed == (1, 5)
    assert not path.exists()


def test_empty_language_directory_is_removed_but_the_root_stays(tmp_path: Path) -> None:
    db_path = _db_path(tmp_path)
    root = quarantine_root(db_path)
    _file(
        quarantine_path(db_path, "ru", "1.mp4"),
        age_seconds=QUARANTINE_MAX_AGE_SECONDS + 1,
    )

    sweep_quarantine(db_path, now=_NOW, max_age_seconds=QUARANTINE_MAX_AGE_SECONDS)

    assert root.is_dir()
    assert not (root / "ru").exists()


def test_directory_with_a_fresh_file_stays(tmp_path: Path) -> None:
    db_path = _db_path(tmp_path)
    path = _file(
        quarantine_path(db_path, "ru", "1.mp4"),
        age_seconds=QUARANTINE_MAX_AGE_SECONDS - 1,
    )

    sweep_quarantine(db_path, now=_NOW, max_age_seconds=QUARANTINE_MAX_AGE_SECONDS)

    assert path.exists()
    assert path.parent.is_dir()


def test_missing_quarantine_returns_zero_and_is_not_created(tmp_path: Path) -> None:
    db_path = _db_path(tmp_path)

    removed = sweep_quarantine(db_path, now=_NOW, max_age_seconds=QUARANTINE_MAX_AGE_SECONDS)

    assert removed == (0, 0)
    assert not quarantine_root(db_path).exists()


def test_nested_directories_are_swept_too(tmp_path: Path) -> None:
    db_path = _db_path(tmp_path)
    root = quarantine_root(db_path)
    path = _file(
        root / "ru" / "nested" / "1.mp4",
        age_seconds=QUARANTINE_MAX_AGE_SECONDS + 1,
    )

    removed = sweep_quarantine(db_path, now=_NOW, max_age_seconds=QUARANTINE_MAX_AGE_SECONDS)

    assert removed == (1, 5)
    assert not path.exists()
    assert not (root / "ru").exists()


def test_unlink_error_on_one_file_does_not_stop_the_others(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    db_path = _db_path(tmp_path)
    locked = _file(
        quarantine_path(db_path, "ru", "locked.mp4"),
        age_seconds=QUARANTINE_MAX_AGE_SECONDS + 1,
        data=b"locked",
    )
    other = _file(
        quarantine_path(db_path, "ru", "other.mp4"),
        age_seconds=QUARANTINE_MAX_AGE_SECONDS + 1,
        data=b"other",
    )
    original = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self == locked:
            raise OSError("файл занят")
        original(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)

    removed = sweep_quarantine(db_path, now=_NOW, max_age_seconds=QUARANTINE_MAX_AGE_SECONDS)

    assert removed == (1, 5)
    assert locked.exists()
    assert not other.exists()
    assert any("карантина" in record["message"] for record in log_records)
