"""Retention of terminal uniq attempts and old attempt directories."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from content_factory.db.connection import connect
from content_factory.schemas.database.port import Connection
from content_factory.services.production import uniq_retention
from content_factory.services.production.uniq_retention import (
    cleanup,
    cleanup_if_due,
    cleanup_safely,
)

_NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
_DB = Path("db") / "db.sqlite3"


def _ago(days: float) -> str:
    return (_NOW - timedelta(days=days)).isoformat()


def _claim(
    connection: Connection,
    *,
    profile_id: str = "uniq/shorts_ru",
    source_path: str = "sources/clip.mp4",
    copy_index: int,
    status: str,
    attempt_dir: Path | None = None,
    previous_attempt_dir: Path | None = None,
    published_path: Path | None = None,
    published_result_path: Path | None = None,
) -> None:
    connection.execute(
        """
        INSERT INTO uniq_claims (
            language, profile_id, source_path, copy_index, source_sha256,
            attempt, status, item, run_id, attempt_dir, previous_attempt_dir,
            published_path, published_result_path, owner, lease_until,
            created_at, updated_at
        ) VALUES ('ru', ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, 'owner',
                  '2099-01-01T00:00:00+00:00', ?, ?)
        """,
        (
            profile_id,
            source_path,
            copy_index,
            "a" * 64,
            status,
            f"item-{copy_index}.mp4",
            f"run-{copy_index}",
            None if attempt_dir is None else str(attempt_dir),
            None if previous_attempt_dir is None else str(previous_attempt_dir),
            None if published_path is None else str(published_path),
            None if published_result_path is None else str(published_result_path),
            _ago(30),
            _ago(30),
        ),
    )


def _qc(
    connection: Connection,
    *,
    profile_id: str = "uniq/shorts_ru",
    source_path: str = "sources/clip.mp4",
    copy_index: int,
    status: str | None,
) -> None:
    if status is None:
        return
    connection.execute(
        """
        INSERT INTO uniq_qc (
            profile_id, source_path, copy_index, status, owner, lease_until,
            attempt, result_sha256, output_sha256, reason, checked_at,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, '', '2099-01-01T00:00:00+00:00', 1,
                  'r', 'o', NULL, ?, ?, ?)
        """,
        (
            profile_id,
            source_path,
            copy_index,
            status,
            _ago(30),
            _ago(30),
            _ago(30),
        ),
    )


def _attempt(
    connection: Connection,
    *,
    copy_index: int,
    attempt: int = 1,
    status: str = "failed",
    days: float = 8,
) -> None:
    connection.execute(
        """
        INSERT INTO uniq_attempts (
            profile_id, source_path, copy_index, attempt, status, reason,
            similarity_original, similarity_max_sibling, created_at
        ) VALUES ('uniq/shorts_ru', 'sources/clip.mp4', ?, ?, ?, 'reason',
                  0.2, NULL, ?)
        """,
        (copy_index, attempt, status, _ago(days)),
    )


def _old(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    stamp = (_NOW - timedelta(days=8)).timestamp()
    os.utime(path, (stamp, stamp))
    return path


def _seed(tmp_path: Path) -> tuple[Path, Path]:
    db_path = tmp_path / _DB
    work_dir = tmp_path / "work"
    connection = connect(db_path)
    try:
        # Copy 1: terminal failed copy, old attempt rows and directories.
        old_one = _old(work_dir / "attempts" / "clip.mp4" / "attempt-1")
        _claim(connection, copy_index=1, status="completed", attempt_dir=old_one)
        _qc(connection, copy_index=1, status="failed")
        _attempt(connection, copy_index=1, attempt=1, days=8)
        _attempt(connection, copy_index=1, attempt=2, status="passed", days=1)

        # Copy 2: active QC running copy must keep old rows and directory.
        old_two = _old(work_dir / "attempts" / "clip.mp4" / "attempt-2")
        _claim(connection, copy_index=2, status="completed", attempt_dir=old_two)
        _qc(connection, copy_index=2, status="running")
        _attempt(connection, copy_index=2, attempt=1, days=8)

        # Copy 3: active producer retry claim.
        old_three = _old(work_dir / "attempts" / "clip.mp4" / "attempt-3")
        _claim(connection, copy_index=3, status="retry", attempt_dir=old_three)
        _attempt(connection, copy_index=3, attempt=1, days=8)

        # Copy 4: completed claim waiting for a QC row without any qc record.
        old_four = _old(work_dir / "attempts" / "clip.mp4" / "attempt-4")
        _claim(connection, copy_index=4, status="completed", attempt_dir=old_four)
        _attempt(connection, copy_index=4, attempt=1, days=8)

        # Copy 5: passed copy; old attempt row is terminal, published files in
        # its old attempt directory and stock outside must survive.
        old_five = _old(work_dir / "attempts" / "clip.mp4" / "attempt-5")
        published_dir = old_five / "published"
        published = published_dir / "copy.mp4"
        published.parent.mkdir(parents=True, exist_ok=True)
        published.write_bytes(b"video")
        published_result = published_dir / "copy.mp4.json"
        published_result.write_text("{}", encoding="utf-8")
        stock = tmp_path / "stock" / "accepted.mp4"
        stock.parent.mkdir(parents=True, exist_ok=True)
        stock.write_bytes(b"stock")
        os.utime(stock, (0, 0))
        _claim(
            connection,
            copy_index=5,
            status="completed",
            attempt_dir=old_five,
            published_path=published,
            published_result_path=published_result,
        )
        _qc(connection, copy_index=5, status="passed")
        _attempt(connection, copy_index=5, attempt=1, status="passed", days=8)
        connection.commit()
    finally:
        connection.close()
    return db_path, work_dir


def test_cleanup_removes_only_old_terminal_attempts_and_keeps_active_copies(
    tmp_path: Path,
) -> None:
    db_path, work_dir = _seed(tmp_path)

    deleted = cleanup(db_path, _NOW, work_dir=work_dir)

    connection = connect(db_path)
    try:
        rows = connection.execute(
            "SELECT copy_index, attempt, status FROM uniq_attempts ORDER BY copy_index, attempt"
        ).fetchall()
    finally:
        connection.close()
    assert [(row["copy_index"], row["attempt"], row["status"]) for row in rows] == [
        (1, 2, "passed"),
        (2, 1, "failed"),
        (3, 1, "failed"),
        (4, 1, "failed"),
    ]
    assert deleted == 3  # two terminal rows + attempt-1 directory
    root = work_dir / "attempts" / "clip.mp4"
    assert not (root / "attempt-1").exists()
    assert (root / "attempt-5").exists()
    assert (root / "attempt-2").exists()
    assert (root / "attempt-3").exists()
    assert (root / "attempt-4").exists()
    # Published artifacts and accepted stock survive even when old.
    assert (root / "attempt-5" / "published" / "copy.mp4").read_bytes() == b"video"
    assert (tmp_path / "stock" / "accepted.mp4").read_bytes() == b"stock"
    # Second run is idempotent.
    assert cleanup(db_path, _NOW, work_dir=work_dir) == 0


def test_cleanup_protects_published_paths_inside_attempt_directories(tmp_path: Path) -> None:
    db_path = tmp_path / _DB
    work_dir = tmp_path / "work"
    attempt_dir = _old(work_dir / "attempts" / "clip.mp4" / "attempt-1")
    published = attempt_dir / "published.mp4"
    published.write_bytes(b"video")
    os.utime(published, (0, 0))
    connection = connect(db_path)
    try:
        _claim(
            connection,
            copy_index=1,
            status="completed",
            attempt_dir=attempt_dir,
            published_path=published,
        )
        _qc(connection, copy_index=1, status="passed")
        _attempt(connection, copy_index=1, attempt=1, status="passed", days=8)
        connection.commit()
    finally:
        connection.close()

    cleanup(db_path, _NOW, work_dir=work_dir)

    assert attempt_dir.is_dir()
    assert published.is_file()


def test_cleanup_if_due_runs_once_per_day_and_shares_the_stamp(tmp_path: Path) -> None:
    db_path, work_dir = _seed(tmp_path)
    connection = connect(db_path)
    try:
        _claim(connection, copy_index=6, status="completed")
        _qc(connection, copy_index=6, status="failed")
        _attempt(connection, copy_index=6, attempt=1, days=8)
        connection.commit()
    finally:
        connection.close()

    first = cleanup_if_due(db_path, _NOW, work_dir=work_dir)
    assert first >= 3
    connection = connect(db_path)
    try:
        stamp = connection.execute(
            "SELECT last_cleanup_at FROM runtime_state WHERE id = 1"
        ).fetchone()
        row = connection.execute(
            "SELECT COUNT(*) AS count FROM uniq_attempts WHERE copy_index = 6"
        ).fetchone()
    finally:
        connection.close()
    assert stamp is not None and stamp["last_cleanup_at"] == _NOW.isoformat()
    assert row is not None and row["count"] == 0

    assert cleanup_if_due(db_path, _NOW + timedelta(hours=23), work_dir=work_dir) == 0
    connection = connect(db_path)
    try:
        _attempt(connection, copy_index=7, attempt=1, status="failed", days=8)
        _claim(connection, copy_index=7, status="completed")
        _qc(connection, copy_index=7, status="failed")
        connection.commit()
    finally:
        connection.close()
    assert cleanup_if_due(db_path, _NOW + timedelta(days=2), work_dir=work_dir) == 1


def test_cleanup_safely_returns_zero_for_a_broken_database(tmp_path: Path) -> None:
    broken = tmp_path / "broken"
    broken.mkdir()
    db_path = broken / _DB
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"not a database")

    assert cleanup_safely(db_path, _NOW) == 0
    assert uniq_retention.ATTEMPT_TTL_DAYS == 7


def test_cleanup_keeps_old_attempt_with_nested_published_artifacts(tmp_path: Path) -> None:
    db_path = tmp_path / _DB
    work_dir = tmp_path / "work"
    attempt_dir = work_dir / "attempts" / "clip.mp4" / "attempt-1"
    published = attempt_dir / "published" / "deep" / "copy.mp4"
    published.parent.mkdir(parents=True, exist_ok=True)
    published.write_bytes(b"video")
    published_result = published.with_name("copy.mp4.json")
    published_result.write_text("{}", encoding="utf-8")
    old_stamp = (_NOW - timedelta(days=8)).timestamp()
    os.utime(published, (old_stamp, old_stamp))
    os.utime(published_result, (old_stamp, old_stamp))
    os.utime(attempt_dir, (old_stamp, old_stamp))
    connection = connect(db_path)
    try:
        _claim(
            connection,
            copy_index=1,
            status="completed",
            attempt_dir=attempt_dir,
            published_path=published,
            published_result_path=published_result,
        )
        _qc(connection, copy_index=1, status="passed")
        _attempt(connection, copy_index=1, attempt=1, status="passed", days=8)
        connection.commit()
    finally:
        connection.close()

    cleanup(db_path, _NOW, work_dir=work_dir)

    assert attempt_dir.is_dir()
    assert published.is_file()
    assert published_result.is_file()


def test_cleanup_skips_symlinked_file_directory_and_attempts_root(tmp_path: Path) -> None:
    db_path = tmp_path / _DB
    connection = connect(db_path)
    connection.commit()
    connection.close()

    external = tmp_path / "external"
    external_attempt = _old(external / "attempt-1")
    (external_attempt / "keep.txt").write_text("external", encoding="utf-8")
    old_stamp = (_NOW - timedelta(days=8)).timestamp()
    os.utime(external_attempt, (old_stamp, old_stamp))

    work_dir = tmp_path / "work"
    (work_dir / "attempts").mkdir(parents=True)
    (work_dir / "attempts" / "clip.mp4").symlink_to(external, target_is_directory=True)

    assert cleanup(db_path, _NOW, work_dir=work_dir) == 0
    assert external_attempt.is_dir()
    assert (external_attempt / "keep.txt").is_file()

    real_attempts = tmp_path / "real_attempts"
    real_file = _old(real_attempts / "clip.mp4" / "attempt-1")
    (real_file / "keep.txt").write_text("external", encoding="utf-8")
    os.utime(real_file, (old_stamp, old_stamp))
    symlink_work = tmp_path / "symlink_work"
    symlink_work.mkdir()
    (symlink_work / "attempts").symlink_to(real_attempts, target_is_directory=True)

    assert cleanup(db_path, _NOW, work_dir=symlink_work) == 0
    assert real_file.is_dir()
    assert (real_file / "keep.txt").is_file()
