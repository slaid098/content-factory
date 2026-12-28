"""Lifecycle of supplier cycles on a temporary SQLite database."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tests.unit.supplier.supplier_helpers import seed_cycle

from content_factory.db.connection import connect
from content_factory.exceptions.errors import SupplierError
from content_factory.services.supplier.cycles import (
    CYCLE_TIMEOUT_HOURS,
    close_cycle,
    cycle_funnel,
    cycle_history,
    expired_cycles,
    open_cycle,
    open_cycles,
    ready_cycles,
    zero_streak,
)
from content_factory.services.supplier.query_journal import analyse_next_cycle, next_cycle_queries

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)


def _db(tmp_path: Path) -> Path:
    return tmp_path / "db" / "db.sqlite3"


def _finish(
    db_path: Path,
    cycle_id: int,
    *,
    now: datetime = _NOW,
    links: int = 10,
    dups: int = 0,
    stored: int = 1,
    browser_seconds: float = 60.0,
    stop_reason: str = "done",
) -> None:
    """Mark every planned query of a cycle as executed."""
    connection = connect(db_path)
    try:
        connection.execute(
            """
            UPDATE supplier_cycle_queries
            SET started_at = ?, finished_at = ?, links = ?, dups = ?, stored = ?,
                browser_seconds = ?, stop_reason = ?
            WHERE cycle_id = ?
            """,
            (
                now.isoformat(),
                now.isoformat(),
                links,
                dups,
                stored,
                browser_seconds,
                stop_reason,
                cycle_id,
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _video(
    db_path: Path,
    video_id: str,
    *,
    cycle_id: int,
    status: str,
    query: str = "query",
    reason: str | None = None,
    description: str = "",
) -> None:
    """Insert one video row with the given cycle and status."""
    connection = connect(db_path)
    try:
        connection.execute(
            """
            INSERT INTO videos (
                video_id, language, url, author, query, status, cycle_id,
                reject_reason, description, discovered_at, updated_at
            ) VALUES (?, 'ru', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                video_id,
                f"https://www.tiktok.com/@author-{video_id}/video/{video_id}",
                f"author-{video_id}",
                query,
                status,
                cycle_id,
                reason,
                description,
                _NOW.isoformat(),
                _NOW.isoformat(),
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _status(db_path: Path, video_id: str) -> tuple[str, str | None]:
    """Read the status and reject reason of one video."""
    connection = connect(db_path)
    try:
        row = connection.execute(
            "SELECT status, reject_reason FROM videos WHERE video_id = ?",
            (video_id,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return str(row["status"]), None if row["reject_reason"] is None else str(row["reject_reason"])


def _description(db_path: Path, video_id: str) -> str:
    """Read the stored description of one video."""
    connection = connect(db_path)
    try:
        row = connection.execute(
            "SELECT description FROM videos WHERE video_id = ?",
            (video_id,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return str(row["description"])


def _cycle_row(db_path: Path, cycle_id: int) -> tuple[str, str | None, str | None]:
    """Read the status, close moment and analysis moment of one cycle."""
    connection = connect(db_path)
    try:
        row = connection.execute(
            "SELECT status, closed_at, analysed_at FROM supplier_cycles WHERE id = ?",
            (cycle_id,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return (
        str(row["status"]),
        None if row["closed_at"] is None else str(row["closed_at"]),
        None if row["analysed_at"] is None else str(row["analysed_at"]),
    )


def test_open_cycle_rejects_an_empty_batch(tmp_path: Path) -> None:
    with pytest.raises(SupplierError, match="без запросов"):
        open_cycle(_db(tmp_path), "ru", [" ", ""], now=_NOW)


def test_open_cycle_normalizes_and_numbers_queries(tmp_path: Path) -> None:
    db_path = _db(tmp_path)

    cycle_id = open_cycle(db_path, "ru", ["  работа  дома ", "йога", "работа дома"], now=_NOW)

    queries = next_cycle_queries(db_path, _NOW, None)
    assert [(item.cycle_id, item.query, item.position) for item in queries] == [
        (cycle_id, "работа дома", 1),
        (cycle_id, "йога", 2),
    ]


def test_open_cycle_keeps_an_existing_journal_state(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    connection = connect(db_path)
    try:
        connection.execute(
            "INSERT INTO supplier_queries "
            "(language, query, status, attempts, created_at, updated_at) "
            "VALUES ('ru', 'старый', 'cooling', 4, ?, ?)",
            (_NOW.isoformat(), _NOW.isoformat()),
        )
        connection.commit()
    finally:
        connection.close()

    open_cycle(db_path, "ru", ["старый"], now=_NOW)

    connection = connect(db_path)
    try:
        row = connection.execute(
            "SELECT status, attempts FROM supplier_queries "
            "WHERE language = 'ru' AND query = 'старый'"
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    assert (row["status"], row["attempts"]) == ("cooling", 4)


def test_ready_cycle_waits_for_every_terminal_video(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    cycle_id = open_cycle(db_path, "ru", ["первый", "второй"], now=_NOW)
    _finish(db_path, cycle_id)
    _video(db_path, "1", cycle_id=cycle_id, status="downloaded")
    _video(db_path, "2", cycle_id=cycle_id, status="approved")

    assert ready_cycles(db_path) == []

    connection = connect(db_path)
    try:
        connection.execute(
            "UPDATE videos SET status = 'rejected', reject_reason = 'views' WHERE video_id = '2'"
        )
        connection.commit()
    finally:
        connection.close()

    assert [item.id for item in ready_cycles(db_path)] == [cycle_id]


def test_cycle_without_queries_is_never_ready(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    seed_cycle(db_path, [], opened_at=_NOW)

    assert ready_cycles(db_path) == []


def test_close_cycle_rejects_only_its_own_leftover_cards(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    first = open_cycle(db_path, "ru", ["первый"], now=_NOW)
    second = open_cycle(db_path, "ru", ["второй"], now=_NOW)
    _video(db_path, "leftover", cycle_id=first, status="found", description="лишнее")
    _video(db_path, "downloaded", cycle_id=first, status="downloaded", description="нужное")
    _video(db_path, "other", cycle_id=second, status="found")

    assert close_cycle(db_path, first, now=_NOW + _HOUR, reject_reason="cycle_timeout")

    assert _status(db_path, "leftover") == ("rejected", "cycle_timeout")
    assert _status(db_path, "downloaded") == ("downloaded", None)
    assert _status(db_path, "other") == ("found", None)
    assert _description(db_path, "leftover") == ""
    assert _description(db_path, "downloaded") == "нужное"
    assert _description(db_path, "other") == ""
    assert _cycle_row(db_path, first)[0] == "closed"
    assert _cycle_row(db_path, second)[0] == "open"


def test_expired_cycle_uses_the_24_hour_fuse(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    old = open_cycle(db_path, "ru", ["старый"], now=_NOW - _DAY - _HOUR)
    fresh = open_cycle(db_path, "ru", ["новый"], now=_NOW - _HOUR)

    expired = expired_cycles(db_path, _NOW)

    assert [item.id for item in expired] == [old]
    assert CYCLE_TIMEOUT_HOURS == 24
    assert fresh not in [item.id for item in expired]


def test_stored_pause_freezes_the_fuse_timer(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    opened = _NOW - _DAY - _HOUR
    cycle_id = open_cycle(db_path, "ru", ["старый"], now=opened)
    pause_start = opened + _HOUR
    pause_end = pause_start + timedelta(hours=2)

    assert expired_cycles(db_path, _NOW) != []
    assert (
        expired_cycles(
            db_path,
            _NOW,
            pause_start=pause_start,
            pause_end=pause_end,
        )
        == []
    )
    assert cycle_id not in [
        item.id
        for item in expired_cycles(
            db_path,
            _NOW,
            pause_start=pause_start,
            pause_end=pause_end,
        )
    ]


def test_analyse_claims_a_closed_cycle_once(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    cycle_id = open_cycle(db_path, "ru", ["первый"], now=_NOW)
    _finish(db_path, cycle_id)
    close_cycle(db_path, cycle_id, now=_NOW + _HOUR)

    funnel = analyse_next_cycle(
        db_path,
        _NOW + 2 * _HOUR,
        cooldown_days=7,
    )

    assert funnel is not None
    assert funnel.cycle_id == cycle_id
    assert funnel.executed == 1
    status, _, analysed_at = _cycle_row(db_path, cycle_id)
    assert status == "analysed"
    assert analysed_at is not None
    assert (
        analyse_next_cycle(
            db_path,
            _NOW + 3 * _HOUR,
            cooldown_days=7,
        )
        is None
    )


def test_cycle_funnel_counts_the_whole_chain(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    cycle_id = open_cycle(db_path, "ru", ["первый", "второй"], now=_NOW)
    _finish(db_path, cycle_id, links=9, dups=2, stored=4, browser_seconds=42.5)
    _video(db_path, "1", cycle_id=cycle_id, status="downloaded")
    _video(db_path, "2", cycle_id=cycle_id, status="rejected", reason="views")

    funnel = cycle_funnel(db_path, cycle_id)

    assert funnel.queries == 2
    assert funnel.executed == 2
    assert (funnel.links, funnel.dups, funnel.stored) == (18, 4, 8)
    assert funnel.browser_seconds == 85.0
    assert (funnel.found, funnel.approved, funnel.downloaded) == (2, 1, 1)


def test_cycle_history_and_zero_streak_follow_closed_cycles(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    for index in range(3):
        cycle_id = open_cycle(
            db_path,
            "ru",
            [f"запрос-{index}"],
            now=_NOW - timedelta(days=3 - index),
        )
        _finish(db_path, cycle_id, now=_NOW - timedelta(days=3 - index))
        close_cycle(db_path, cycle_id, now=_NOW - timedelta(days=3 - index) + _HOUR)

    history = cycle_history(db_path, 10)

    assert [item.cycle_id for item in history] == [3, 2, 1]
    assert zero_streak(history) == 3


def test_open_cycles_are_ordered_oldest_first(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    newer = open_cycle(db_path, "ru", ["новый"], now=_NOW)
    older = open_cycle(db_path, "ru", ["старый"], now=_NOW - _DAY)

    assert [item.id for item in open_cycles(db_path)] == [older, newer]


def test_cycle_funnel_counts_drift_queries(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    cycle_id = open_cycle(db_path, "ru", ["запрос"], now=_NOW)
    _finish(db_path, cycle_id, links=0, stored=0, stop_reason="extraction_drift")
    close_cycle(db_path, cycle_id, now=_NOW + _HOUR)

    funnel = cycle_funnel(db_path, cycle_id)

    assert funnel.executed == 1
    assert funnel.drifts == 1
    assert zero_streak([funnel]) == 0


def test_three_drift_cycles_do_not_start_a_zero_streak(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    for index in range(3):
        moment = _NOW - timedelta(days=3 - index)
        cycle_id = open_cycle(db_path, "ru", [f"запрос-{index}"], now=moment)
        _finish(
            db_path,
            cycle_id,
            now=moment,
            links=0,
            stored=0,
            stop_reason="extraction_drift",
        )
        close_cycle(db_path, cycle_id, now=moment + _HOUR)

    history = cycle_history(db_path, 10)

    assert [item.drifts for item in history] == [1, 1, 1]
    assert zero_streak(history) == 0


def test_drift_cycle_does_not_displace_three_real_empty_cycles(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    for index in range(3):
        moment = _NOW - timedelta(days=3 - index)
        cycle_id = open_cycle(db_path, "ru", [f"пустой-{index}"], now=moment)
        _finish(db_path, cycle_id, now=moment, links=10, stored=1)
        close_cycle(db_path, cycle_id, now=moment + _HOUR)
    drift_id = open_cycle(db_path, "ru", ["drift"], now=_NOW)
    _finish(
        db_path,
        drift_id,
        now=_NOW,
        links=0,
        stored=0,
        stop_reason="extraction_drift",
    )
    close_cycle(db_path, drift_id, now=_NOW + _HOUR)

    history = cycle_history(db_path, 10)

    assert [item.drifts for item in history] == [1, 0, 0, 0]
    assert zero_streak(history) == 3
