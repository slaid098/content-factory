"""The supplier query journal on a temporary SQLite database."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from tests.unit.supplier.supplier_helpers import make_video

from content_factory.db.connection import connect
from content_factory.schemas.supplier.video import DownloadedVideo
from content_factory.services.supplier.query_journal import (
    pick_queries,
    query_stats,
    recent_queries,
    record_attempts,
    refresh_states,
    sync_seed_queries,
)
from content_factory.services.supplier.repository import Repository

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_DAY = timedelta(days=1)


def _db(tmp_path: Path) -> Path:
    return tmp_path / "db" / "db.sqlite3"


def _download(db_path: Path, query: str, *, video_id: str = "1") -> None:
    repo = Repository(db_path)
    video = make_video(video_id, f"author-{video_id}", query=query)
    assert repo.add_found(video)
    repo.save_download(
        DownloadedVideo(video=video, path=f"videos/{video_id}.mp4", sha256=video_id, size=1)
    )


def test_sync_seed_does_not_duplicate_and_adds_new_rows(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    sync_seed_queries(db_path, "ru", ["первый", "второй"], _NOW)
    sync_seed_queries(db_path, "ru", ["второй", "третий"], _NOW + _DAY)

    stats = {item.query: item for item in query_stats(db_path, "ru")}

    assert set(stats) == {"первый", "второй", "третий"}
    assert all(item.attempts == 0 for item in stats.values())
    assert set(pick_queries(db_path, "ru", 10, _NOW)) == {"первый", "второй", "третий"}


def test_removed_seed_query_keeps_its_journal_row(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    sync_seed_queries(db_path, "ru", ["первый", "второй"], _NOW)

    sync_seed_queries(db_path, "ru", ["второй"], _NOW)

    assert {item.query for item in query_stats(db_path, "ru")} == {"первый", "второй"}


def test_pick_queries_skips_cooling_and_retired(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    sync_seed_queries(db_path, "ru", ["первый", "второй"], _NOW)
    record_attempts(db_path, "ru", ["первый"], _NOW)
    record_attempts(db_path, "ru", ["первый"], _NOW)
    refresh_states(db_path, "ru", _NOW, cooldown_days=7, retire_after=3)

    assert pick_queries(db_path, "ru", 10, _NOW + _DAY) == ["второй"]

    later = _NOW + timedelta(days=8)
    refresh_states(db_path, "ru", later, cooldown_days=7, retire_after=3)
    record_attempts(db_path, "ru", ["первый"], later)
    refresh_states(db_path, "ru", later, cooldown_days=7, retire_after=3)

    assert pick_queries(db_path, "ru", 10, later) == ["второй"]
    assert query_stats(db_path, "ru")[-1].status == "retired"


def test_two_empty_attempts_cool_for_seven_days(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    sync_seed_queries(db_path, "ru", ["первый"], _NOW)
    record_attempts(db_path, "ru", ["первый"], _NOW)
    refresh_states(db_path, "ru", _NOW, cooldown_days=7, retire_after=3)
    record_attempts(db_path, "ru", ["первый"], _NOW)
    refresh_states(db_path, "ru", _NOW, cooldown_days=7, retire_after=3)

    stat = query_stats(db_path, "ru")[0]
    assert stat.status == "cooling"
    assert stat.cooldown_until is not None
    assert pick_queries(db_path, "ru", 10, _NOW + _DAY) == []

    refresh_states(db_path, "ru", _NOW + timedelta(days=8), cooldown_days=7, retire_after=3)

    assert query_stats(db_path, "ru")[0].status == "active"
    assert pick_queries(db_path, "ru", 10, _NOW + timedelta(days=8)) == ["первый"]


def test_third_empty_attempt_retires_the_query(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    sync_seed_queries(db_path, "ru", ["первый"], _NOW)
    for _ in range(2):
        record_attempts(db_path, "ru", ["первый"], _NOW)
        refresh_states(db_path, "ru", _NOW, cooldown_days=7, retire_after=3)
    later = _NOW + timedelta(days=8)
    refresh_states(db_path, "ru", later, cooldown_days=7, retire_after=3)
    record_attempts(db_path, "ru", ["первый"], later)
    refresh_states(db_path, "ru", later, cooldown_days=7, retire_after=3)

    stat = query_stats(db_path, "ru")[0]
    assert stat.status == "retired"
    assert stat.attempts == 3
    assert pick_queries(db_path, "ru", 10, later) == []


def test_downloaded_query_scores_above_an_empty_one(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    sync_seed_queries(db_path, "ru", ["первый", "второй"], _NOW)
    record_attempts(db_path, "ru", ["первый", "второй"], _NOW)
    _download(db_path, "первый")

    stats = {item.query: item for item in query_stats(db_path, "ru")}

    assert stats["первый"].downloaded == 1
    assert stats["первый"].score > stats["второй"].score
    assert pick_queries(db_path, "ru", 10, _NOW) == ["первый", "второй"]


def test_pick_queries_prefers_a_never_used_query_on_equal_score(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    sync_seed_queries(db_path, "ru", ["использованный", "неиспользованный"], _NOW)
    for _ in range(4):
        record_attempts(db_path, "ru", ["использованный"], _NOW)
    _download(db_path, "использованный", video_id="1")
    _download(db_path, "использованный", video_id="2")

    stats = {item.query: item for item in query_stats(db_path, "ru")}

    assert stats["использованный"].score == stats["неиспользованный"].score
    assert pick_queries(db_path, "ru", 10, _NOW) == [
        "неиспользованный",
        "использованный",
    ]


def test_recent_queries_follow_last_use_not_score(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    sync_seed_queries(db_path, "ru", ["старый", "новый", "без попыток"], _NOW)
    record_attempts(db_path, "ru", ["старый"], _NOW)
    record_attempts(db_path, "ru", ["новый"], _NOW + _DAY)
    _download(db_path, "старый")

    stats = {item.query: item for item in query_stats(db_path, "ru")}

    assert stats["старый"].score > stats["новый"].score
    assert recent_queries(db_path, "ru", 10) == ["новый", "старый", "без попыток"]
    assert recent_queries(db_path, "ru", 2) == ["новый", "старый"]


def test_record_attempts_sets_the_last_used_moment(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    sync_seed_queries(db_path, "ru", ["первый"], _NOW)
    record_attempts(db_path, "ru", ["первый"], _NOW + _DAY)

    connection = connect(db_path)
    try:
        row = connection.execute(
            "SELECT attempts, last_used_at FROM supplier_queries WHERE query = ?",
            ("первый",),
        ).fetchone()
    finally:
        connection.close()

    assert row is not None
    assert row["attempts"] == 1
    assert row["last_used_at"] == (_NOW + _DAY).isoformat()
