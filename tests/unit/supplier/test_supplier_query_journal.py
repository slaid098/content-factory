"""The supplier query journal on a temporary SQLite database."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tests.unit.supplier.supplier_helpers import make_video, seed_cycle

from content_factory.db.connection import connect
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.supplier.query import QueryPerformance
from content_factory.schemas.supplier.runtime import CycleQuery
from content_factory.schemas.supplier.video import DownloadedVideo
from content_factory.services.supplier.cycles import close_cycle, open_cycle
from content_factory.services.supplier.query_journal import (
    _policy_keep,
    analyse_next_cycle,
    apply_query_policy,
    cycle_stats,
    next_cycle_queries,
    pick_queries,
    query_stats,
    rank_queries,
    recent_queries,
    record_attempts,
    record_cycle_query,
    refresh_states,
    select_survivors,
    sync_seed_queries,
)
from content_factory.services.supplier.query_state import CYCLE_KEEP, ZERO_CYCLE_KEEP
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


def test_next_cycle_queries_returns_unstarted_rows_in_position_order(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    seed_cycle(db_path, ["второй", "первый"], opened_at=_NOW, started={"второй"})

    queries = next_cycle_queries(db_path, _NOW, 10)

    assert [item.query for item in queries] == ["первый"]
    assert queries[0].cycle_id == 1
    assert queries[0].language == "ru"
    assert queries[0].position == 2


def test_next_cycle_queries_keeps_the_planned_position_order(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    seed_cycle(db_path, ["второй", "первый"], opened_at=_NOW)

    assert [item.query for item in next_cycle_queries(db_path, _NOW, 10)] == [
        "второй",
        "первый",
    ]


def test_next_cycle_queries_honours_the_limit(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    seed_cycle(db_path, ["первый", "второй"], opened_at=_NOW)

    assert [item.query for item in next_cycle_queries(db_path, _NOW, 1)] == ["первый"]
    assert next_cycle_queries(db_path, _NOW, 0) == []


def test_next_cycle_queries_returns_the_whole_remainder_without_a_limit(
    tmp_path: Path,
) -> None:
    db_path = _db(tmp_path)
    seed_cycle(db_path, ["первый", "второй", "третий"], opened_at=_NOW, started={"второй"})

    assert [item.query for item in next_cycle_queries(db_path, _NOW, None)] == [
        "первый",
        "третий",
    ]


def test_next_cycle_queries_skips_closed_and_future_cycles(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    seed_cycle(db_path, ["закрытый"], opened_at=_NOW, status="closed")

    assert next_cycle_queries(db_path, _NOW, 10) == []

    seed_cycle(db_path, ["будущий"], opened_at=_NOW + _DAY, cycle_id=2)

    assert next_cycle_queries(db_path, _NOW, 10) == []


def test_record_cycle_query_writes_the_run_and_hides_the_row(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    seed_cycle(db_path, ["первый"], opened_at=_NOW)
    query = next_cycle_queries(db_path, _NOW, 10)[0]
    finished = _NOW + timedelta(seconds=42)

    record_cycle_query(
        db_path,
        query,
        started_at=_NOW,
        now=finished,
        links=9,
        dups=3,
        stored=5,
        browser_seconds=41.5,
        stop_reason="done",
    )

    connection = connect(db_path)
    try:
        row = connection.execute(
            "SELECT started_at, finished_at, links, dups, stored, browser_seconds, stop_reason "
            "FROM supplier_cycle_queries WHERE cycle_id = ? AND query = ?",
            (1, "первый"),
        ).fetchone()
    finally:
        connection.close()

    assert row is not None
    assert row["started_at"] == _NOW.isoformat()
    assert row["finished_at"] == finished.isoformat()
    assert (row["links"], row["dups"], row["stored"]) == (9, 3, 5)
    assert row["browser_seconds"] == 41.5
    assert row["stop_reason"] == "done"
    assert next_cycle_queries(db_path, _NOW, 10) == []


def test_record_cycle_query_rejects_an_unknown_row(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    query = CycleQuery(
        cycle_id=1,
        language="ru",
        query="missing",
        position=1,
        started_at=None,
        finished_at=None,
        links=0,
        dups=0,
        stored=0,
        browser_seconds=0.0,
        stop_reason=None,
    )

    with pytest.raises(SupplierError, match="запрос цикла не найден"):
        record_cycle_query(
            db_path,
            query,
            started_at=_NOW,
            now=_NOW,
            links=0,
            dups=0,
            stored=0,
            browser_seconds=0.0,
            stop_reason="done",
        )


def test_next_cycle_queries_reads_only_the_oldest_open_cycle(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    seed_cycle(db_path, ["старый"], opened_at=_NOW - _DAY, cycle_id=1)
    seed_cycle(db_path, ["новый"], opened_at=_NOW, cycle_id=2)

    queries = next_cycle_queries(db_path, _NOW, 10)

    assert [(item.cycle_id, item.query) for item in queries] == [(1, "старый")]


def test_next_cycle_queries_selects_an_explicit_cycle(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    seed_cycle(db_path, ["старый"], opened_at=_NOW - _DAY, cycle_id=1)
    seed_cycle(db_path, ["новый"], opened_at=_NOW, cycle_id=2)

    queries = next_cycle_queries(db_path, _NOW, 10, cycle_id=2)

    assert [(item.cycle_id, item.query) for item in queries] == [(2, "новый")]


def test_next_cycle_queries_skips_a_language_without_a_deficit(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    seed_cycle(
        db_path,
        ["насыщенный"],
        opened_at=_NOW - _DAY,
        cycle_id=1,
        language="ru",
    )
    seed_cycle(db_path, ["дефицитный"], opened_at=_NOW, cycle_id=2, language="en")

    queries = next_cycle_queries(db_path, _NOW, 10, languages=("en",))

    assert [(item.cycle_id, item.language, item.query) for item in queries] == [
        (2, "en", "дефицитный")
    ]
    assert next_cycle_queries(db_path, _NOW, 10, languages=("de",)) == []
    assert next_cycle_queries(db_path, _NOW, 10, languages=()) == []


def _cycle_query(cycle_id: int, query: str) -> CycleQuery:
    """Build the planned row of one cycle query."""
    return CycleQuery(
        cycle_id=cycle_id,
        language="ru",
        query=query,
        position=1,
        started_at=None,
        finished_at=None,
        links=0,
        dups=0,
        stored=0,
        browser_seconds=0.0,
        stop_reason=None,
    )


def _record(
    db_path: Path,
    cycle_id: int,
    query: str,
    *,
    finished_at: datetime,
    links: int = 10,
    dups: int = 0,
    stored: int = 0,
    browser_seconds: float = 60.0,
    stop_reason: str = "done",
) -> None:
    """Record one finished cycle query."""
    record_cycle_query(
        db_path,
        _cycle_query(cycle_id, query),
        started_at=finished_at - timedelta(seconds=browser_seconds),
        now=finished_at,
        links=links,
        dups=dups,
        stored=stored,
        browser_seconds=browser_seconds,
        stop_reason=stop_reason,
    )


def _closed_cycle(
    db_path: Path,
    queries: list[str],
    *,
    opened_at: datetime,
    stop_reason: str = "done",
) -> int:
    """Open and close one cycle whose queries share the given stop reason."""
    cycle_id = open_cycle(db_path, "ru", queries, now=opened_at)
    drift = stop_reason == "extraction_drift"
    for index, query in enumerate(queries):
        _record(
            db_path,
            cycle_id,
            query,
            finished_at=opened_at + timedelta(seconds=index),
            links=0 if drift else 10,
            stored=0 if drift else 1,
            stop_reason=stop_reason,
        )
    assert close_cycle(db_path, cycle_id, now=opened_at + timedelta(hours=1))
    return cycle_id


def _cycle_video(
    db_path: Path,
    video_id: str,
    query: str,
    *,
    cycle_id: int | None,
    status: str = "downloaded",
) -> None:
    """Insert one video of a cycle query with the given status."""
    connection = connect(db_path)
    try:
        connection.execute(
            """
            INSERT INTO videos (
                video_id, language, url, author, query, status, cycle_id,
                discovered_at, updated_at
            ) VALUES (?, 'ru', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                video_id,
                f"https://www.tiktok.com/@author-{video_id}/video/{video_id}",
                f"author-{video_id}",
                query,
                status,
                cycle_id,
                _NOW.isoformat(),
                _NOW.isoformat(),
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _journal_row(db_path: Path, query: str) -> tuple[str, str | None, int]:
    """Read the status, cooldown and attempts of one journal query."""
    connection = connect(db_path)
    try:
        row = connection.execute(
            "SELECT status, cooldown_until, attempts FROM supplier_queries "
            "WHERE language = 'ru' AND query = ?",
            (query,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return (
        str(row["status"]),
        None if row["cooldown_until"] is None else str(row["cooldown_until"]),
        int(row["attempts"]),
    )


def _journal_times(db_path: Path, query: str) -> tuple[str, str | None, int, str | None]:
    """Read the full attempt state of one journal query."""
    connection = connect(db_path)
    try:
        row = connection.execute(
            "SELECT status, cooldown_until, attempts, last_used_at FROM supplier_queries "
            "WHERE language = 'ru' AND query = ?",
            (query,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return (
        str(row["status"]),
        None if row["cooldown_until"] is None else str(row["cooldown_until"]),
        int(row["attempts"]),
        None if row["last_used_at"] is None else str(row["last_used_at"]),
    )


def _perf(
    query: str,
    *,
    attempts: int,
    reward: float,
    stored: int = 0,
    status: str = "active",
    recent_reward: float | None = None,
    approved: int = 0,
) -> QueryPerformance:
    """Build one cycle statistic without a database."""
    return QueryPerformance(
        language="ru",
        query=query,
        status=status,
        attempts=attempts,
        links=0,
        dups=0,
        stored=stored,
        found=approved,
        approved=approved,
        downloaded=1 if reward else 0,
        rejections=(),
        browser_seconds=60.0,
        reward=reward,
        cooldown_until=None,
        recent_reward=reward if recent_reward is None else recent_reward,
    )


def test_cycle_reward_uses_downloads_per_browser_minute(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    cycle_id = open_cycle(db_path, "ru", ["быстрый", "медленный"], now=_NOW)
    _record(
        db_path, cycle_id, "быстрый", finished_at=_NOW + timedelta(seconds=10), browser_seconds=30.0
    )
    _record(
        db_path,
        cycle_id,
        "медленный",
        finished_at=_NOW + timedelta(seconds=20),
        browser_seconds=120.0,
    )
    _cycle_video(db_path, "1", "быстрый", cycle_id=cycle_id)
    _cycle_video(db_path, "2", "медленный", cycle_id=cycle_id)

    stats = {item.query: item for item in cycle_stats(db_path, "ru")}

    assert stats["быстрый"].reward == 1.0
    assert stats["медленный"].reward == 0.5
    assert rank_queries(list(stats.values()), 2) == ["быстрый", "медленный"]


def test_cycle_stats_keep_the_last_two_runs_old_first(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    for index in range(3):
        moment = _NOW + timedelta(days=index)
        cycle_id = open_cycle(db_path, "ru", ["тема"], now=moment)
        _record(
            db_path,
            cycle_id,
            "тема",
            finished_at=moment,
            browser_seconds=30.0 * (index + 1),
        )
        if index > 0:
            _cycle_video(db_path, f"video-{index}", "тема", cycle_id=cycle_id)

    stat = cycle_stats(db_path, "ru")[0]

    assert stat.attempts == 3
    assert [run.browser_seconds for run in stat.recent_runs] == [60.0, 90.0]
    assert [run.downloaded for run in stat.recent_runs] == [1, 1]
    assert stat.recent_reward == 0.8
    assert stat.reward == 2 / 3
    assert stat.recent_runs[-1].stop_reason == "done"


def test_cycle_stats_ignore_downloads_without_a_cycle(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    sync_seed_queries(db_path, "ru", ["старый"], _NOW)
    _cycle_video(db_path, "1", "старый", cycle_id=None)

    stat = cycle_stats(db_path, "ru")[0]

    assert stat.downloaded == 0
    assert stat.reward == 0.0


def test_rank_queries_reserves_a_slot_for_a_fresh_query() -> None:
    top = _perf("касса", attempts=5, reward=10.0, stored=3)
    fresh = _perf("новый", attempts=0, reward=0.0)

    assert rank_queries([top, fresh], 2) == ["касса", "новый"]
    assert rank_queries([top, fresh], 1) == ["новый"]


def test_rank_queries_breaks_equal_reward_by_stored_cards() -> None:
    small = _perf("малый", attempts=2, reward=0.5, stored=1)
    large = _perf("большой", attempts=2, reward=0.5, stored=4)

    assert rank_queries([small, large], 2) == ["большой", "малый"]


def test_rank_queries_skips_cooling_and_retired() -> None:
    cooling = _perf("кулдаун", attempts=2, reward=5.0, status="cooling")
    retired = _perf("пенсия", attempts=3, reward=5.0, status="retired")
    active = _perf("рабочий", attempts=1, reward=1.0)

    assert rank_queries([cooling, retired, active], 5) == ["рабочий"]


def test_one_attempt_stays_and_two_low_yield_attempts_cool_the_worst(
    tmp_path: Path,
) -> None:
    db_path = _db(tmp_path)
    queries = [f"тема-{index}" for index in range(7)]
    first = open_cycle(db_path, "ru", queries, now=_NOW)
    for index, query in enumerate(queries):
        _record(
            db_path,
            first,
            query,
            finished_at=_NOW + timedelta(seconds=index),
            links=100,
            stored=10 - index,
        )

    apply_query_policy(db_path, "ru", _NOW, cooldown_days=7)

    assert all(_journal_row(db_path, query)[2] == 1 for query in queries)
    assert all(_journal_row(db_path, query)[0] == "active" for query in queries)

    second = open_cycle(db_path, "ru", queries, now=_NOW + _DAY)
    for index, query in enumerate(queries):
        _record(
            db_path,
            second,
            query,
            finished_at=_NOW + _DAY + timedelta(seconds=index),
            links=100,
            stored=10 - index,
        )
        if index < 6:
            _cycle_video(db_path, f"video-{index}", query, cycle_id=second)

    apply_query_policy(db_path, "ru", _NOW + _DAY, cooldown_days=7)

    assert _journal_row(db_path, "тема-6")[0] == "cooling"
    assert _journal_row(db_path, "тема-6")[1] == (_NOW + _DAY + timedelta(days=7)).isoformat()
    assert _journal_row(db_path, "тема-0")[0] == "active"
    assert all(_journal_row(db_path, query)[2] == 2 for query in queries)


def test_expired_cooldown_reactivates_the_query(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    first = open_cycle(db_path, "ru", ["тема"], now=_NOW)
    _record(db_path, first, "тема", finished_at=_NOW, links=100, stored=1)

    connection = connect(db_path)
    try:
        connection.execute(
            """
            UPDATE supplier_queries
            SET status = 'cooling', cooldown_until = ?
            WHERE language = 'ru' AND query = 'тема'
            """,
            ((_NOW + _DAY).isoformat(),),
        )
        connection.commit()
    finally:
        connection.close()

    apply_query_policy(
        db_path,
        "ru",
        _NOW + _DAY + timedelta(hours=1),
        cooldown_days=7,
    )

    assert _journal_row(db_path, "тема")[0] == "active"
    assert rank_queries(cycle_stats(db_path, "ru"), 5) == ["тема"]


def test_second_policy_apply_without_a_new_run_changes_nothing(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    cycle_id = open_cycle(db_path, "ru", ["тема"], now=_NOW)
    _record(db_path, cycle_id, "тема", finished_at=_NOW, links=100, stored=1)
    apply_query_policy(db_path, "ru", _NOW, cooldown_days=7)
    before = _journal_times(db_path, "тема")

    changed = apply_query_policy(
        db_path,
        "ru",
        _NOW + timedelta(hours=1),
        cooldown_days=7,
    )

    assert changed == ()
    assert _journal_times(db_path, "тема") == before


def test_legacy_retired_query_is_not_revived_by_the_policy(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    cycle_id = open_cycle(db_path, "ru", ["тема"], now=_NOW)
    _record(db_path, cycle_id, "тема", finished_at=_NOW, links=100, stored=1)
    connection = connect(db_path)
    try:
        connection.execute(
            """
            UPDATE supplier_queries
            SET status = 'retired', attempts = 3
            WHERE language = 'ru' AND query = 'тема'
            """
        )
        connection.commit()
    finally:
        connection.close()

    changed = apply_query_policy(db_path, "ru", _NOW, cooldown_days=7)

    assert changed == ()
    assert _journal_times(db_path, "тема")[0] == "retired"


def test_network_error_does_not_cool_or_lower_the_reward(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    first = open_cycle(db_path, "ru", ["тема"], now=_NOW)
    _record(db_path, first, "тема", finished_at=_NOW, links=10, stored=5)
    _cycle_video(db_path, "1", "тема", cycle_id=first)
    second = open_cycle(db_path, "ru", ["тема"], now=_NOW + _DAY)
    _record(
        db_path,
        second,
        "тема",
        finished_at=_NOW + _DAY,
        links=500,
        stored=500,
        browser_seconds=600.0,
        stop_reason="error",
    )

    changed = apply_query_policy(db_path, "ru", _NOW + _DAY, cooldown_days=7)
    stat = cycle_stats(db_path, "ru")[0]

    assert changed == ("тема",)
    assert _journal_row(db_path, "тема")[0] == "active"
    assert stat.attempts == 1
    assert stat.browser_seconds == 60.0
    assert stat.reward == 1.0
    assert len(stat.recent_runs) == 1


def test_extraction_drift_does_not_cool_or_lower_the_reward(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    first = open_cycle(db_path, "ru", ["тема"], now=_NOW)
    _record(db_path, first, "тема", finished_at=_NOW, links=10, stored=5)
    _cycle_video(db_path, "1", "тема", cycle_id=first)
    second = open_cycle(db_path, "ru", ["тема"], now=_NOW + _DAY)
    _record(
        db_path,
        second,
        "тема",
        finished_at=_NOW + _DAY,
        links=0,
        stored=0,
        browser_seconds=600.0,
        stop_reason="extraction_drift",
    )

    changed = apply_query_policy(db_path, "ru", _NOW + _DAY, cooldown_days=7)
    stat = cycle_stats(db_path, "ru")[0]

    assert changed == ("тема",)
    assert _journal_row(db_path, "тема")[0] == "active"
    assert stat.attempts == 1
    assert stat.browser_seconds == 60.0
    assert stat.reward == 1.0
    assert len(stat.recent_runs) == 1


def test_three_empty_attempts_do_not_retire_the_query(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    for index in range(3):
        moment = _NOW + timedelta(days=index)
        cycle_id = open_cycle(db_path, "ru", ["тема"], now=moment)
        _record(db_path, cycle_id, "тема", finished_at=moment, links=10, stored=0)
        apply_query_policy(db_path, "ru", moment, cooldown_days=7)

    status, cooldown, attempts = _journal_row(db_path, "тема")

    assert (status, cooldown, attempts) == ("active", None, 3)
    assert rank_queries(cycle_stats(db_path, "ru"), 5) == ["тема"]


def test_analysing_a_cycle_applies_the_policy_in_the_same_transaction(
    tmp_path: Path,
) -> None:
    db_path = _db(tmp_path)
    cycle_id = open_cycle(db_path, "ru", ["тема"], now=_NOW)
    _record(db_path, cycle_id, "тема", finished_at=_NOW, links=100, stored=1)
    connection = connect(db_path)
    try:
        connection.execute(
            "UPDATE supplier_cycles SET status = 'closed', closed_at = ? WHERE id = ?",
            ((_NOW + _DAY).isoformat(), cycle_id),
        )
        connection.commit()
    finally:
        connection.close()

    funnel = analyse_next_cycle(
        db_path,
        _NOW + _DAY,
        cooldown_days=7,
    )

    assert funnel is not None
    assert _journal_row(db_path, "тема")[2] == 1


def test_select_survivors_keeps_six_of_ten_judged_queries() -> None:
    stats = [
        _perf(
            f"запрос-{index}",
            attempts=2,
            reward=float(index),
            recent_reward=float(index),
        )
        for index in range(10)
    ]

    assert select_survivors(stats, 6) == [
        "запрос-9",
        "запрос-8",
        "запрос-7",
        "запрос-6",
        "запрос-5",
        "запрос-4",
    ]


def test_select_survivors_keeps_four_unjudged_and_two_best_judged() -> None:
    unjudged = [_perf(f"новый-{index}", attempts=1, reward=0.0) for index in range(4)]
    judged = [
        _perf(f"старый-{index}", attempts=2, reward=float(index), recent_reward=float(index))
        for index in range(6)
    ]

    assert select_survivors([*judged, *unjudged], 6) == [
        "старый-5",
        "старый-4",
        "новый-0",
        "новый-1",
        "новый-2",
        "новый-3",
    ]


def test_select_survivors_returns_all_unjudged_when_they_exceed_keep() -> None:
    unjudged = [_perf(f"новый-{index}", attempts=1, reward=0.0) for index in range(8)]
    judged = [_perf("старый", attempts=2, reward=100.0, recent_reward=100.0)]

    assert select_survivors([*judged, *unjudged], 6) == [f"новый-{index}" for index in range(8)]


def test_two_zero_cycles_keep_only_two_survivors(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    queries = [f"тема-{index}" for index in range(10)]
    for cycle_index in range(2):
        moment = _NOW + timedelta(days=cycle_index)
        cycle_id = open_cycle(db_path, "ru", queries, now=moment)
        for index, query in enumerate(queries):
            _record(
                db_path,
                cycle_id,
                query,
                finished_at=moment + timedelta(seconds=index),
                links=10,
                stored=10 - index,
            )
        connection = connect(db_path)
        try:
            connection.execute(
                "UPDATE supplier_cycles SET status = 'closed', closed_at = ? WHERE id = ?",
                ((moment + _DAY / 2).isoformat(), cycle_id),
            )
            connection.commit()
        finally:
            connection.close()

    apply_query_policy(db_path, "ru", _NOW + _DAY, cooldown_days=7)

    statuses = [_journal_row(db_path, query)[0] for query in queries]
    assert statuses[:2] == ["active", "active"]
    assert statuses[2:] == ["cooling"] * 8


def test_one_zero_cycle_does_not_lower_the_regular_keep(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    for index, downloaded in enumerate((0, 1)):
        moment = _NOW + timedelta(days=index)
        query = f"тема-{index}"
        cycle_id = open_cycle(db_path, "ru", [query], now=moment)
        _record(db_path, cycle_id, query, finished_at=moment, links=10, stored=1)
        if downloaded:
            _cycle_video(db_path, f"video-{index}", query, cycle_id=cycle_id)
        connection = connect(db_path)
        try:
            connection.execute(
                "UPDATE supplier_cycles SET status = 'closed', closed_at = ? WHERE id = ?",
                ((moment + timedelta(hours=1)).isoformat(), cycle_id),
            )
            connection.commit()
        finally:
            connection.close()

    connection = connect(db_path)
    try:
        keep = _policy_keep(connection, "ru")
    finally:
        connection.close()

    assert keep == CYCLE_KEEP
    assert keep != ZERO_CYCLE_KEEP


def test_two_drift_only_cycles_keep_the_regular_limit(tmp_path: Path) -> None:
    db_path = _db(tmp_path)
    _closed_cycle(db_path, ["drift-1"], opened_at=_NOW, stop_reason="extraction_drift")
    _closed_cycle(
        db_path,
        ["drift-2"],
        opened_at=_NOW + _DAY,
        stop_reason="extraction_drift",
    )

    connection = connect(db_path)
    try:
        keep = _policy_keep(connection, "ru")
    finally:
        connection.close()

    assert keep == CYCLE_KEEP
    assert keep != ZERO_CYCLE_KEEP


def test_drift_cycle_does_not_lower_the_limit_next_to_a_real_empty_cycle(
    tmp_path: Path,
) -> None:
    db_path = _db(tmp_path)
    _closed_cycle(db_path, ["пустой"], opened_at=_NOW)
    _closed_cycle(
        db_path,
        ["drift"],
        opened_at=_NOW + _DAY,
        stop_reason="extraction_drift",
    )

    connection = connect(db_path)
    try:
        keep = _policy_keep(connection, "ru")
    finally:
        connection.close()

    assert keep == CYCLE_KEEP
    assert keep != ZERO_CYCLE_KEEP
