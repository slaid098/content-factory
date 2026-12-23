"""Retention of the supplier database on a temporary SQLite file."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.database.port import Connection
from content_factory.services.supplier import retention
from content_factory.services.supplier.retention import cleanup, cleanup_if_due

_NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
_DB = Path("db") / "db.sqlite3"


def _ago(days: float) -> str:
    return (_NOW - timedelta(days=days)).isoformat()


def _seed(tmp_path: Path, fill: Callable[[Connection], None]) -> Path:
    db_path = tmp_path / _DB
    connection = connect(db_path)
    try:
        fill(connection)
        connection.commit()
    finally:
        connection.close()
    return db_path


def _count(db_path: Path, table: str) -> int:
    connection = connect(db_path)
    try:
        row = connection.execute(f"SELECT COUNT(*) AS count FROM {table}").fetchone()
    finally:
        connection.close()
    assert row is not None
    return int(row["count"])


def _video(
    connection: Connection,
    video_id: str,
    *,
    status: str = "rejected",
    days: float = 31,
    description: str = "описание",
    author: str = "author",
) -> None:
    connection.execute(
        """
        INSERT INTO videos (
            video_id, language, url, author, query, description, status,
            discovered_at, updated_at
        ) VALUES (?, 'ru', ?, ?, 'query', ?, ?, ?, ?)
        """,
        (
            video_id,
            f"https://example.test/{video_id}",
            author,
            description,
            status,
            _ago(days),
            _ago(days),
        ),
    )


def _download(
    connection: Connection,
    video_id: str,
    path: str,
    *,
    days: float = 31,
    sha256: str | None = None,
) -> None:
    connection.execute(
        """
        INSERT INTO downloads (video_id, sha256, path, size, downloaded_at)
        VALUES (?, ?, ?, 5, ?)
        """,
        (video_id, sha256 or f"sha-{video_id}", path, _ago(days)),
    )


def _stock(
    connection: Connection,
    path: str,
    *,
    delivered_days: float | None = None,
    created_days: float = 300,
) -> None:
    connection.execute(
        """
        INSERT INTO stock_items (
            path, language, niche, size, created_at, delivered_at
        ) VALUES (?, 'ru', 'general', 5, ?, ?)
        """,
        (path, _ago(created_days), None if delivered_days is None else _ago(delivered_days)),
    )


def _cycle(
    connection: Connection,
    cycle_id: int,
    *,
    status: str,
    opened_days: float = 200,
    closed_days: float | None = None,
    queries: tuple[str, ...] = (),
) -> None:
    connection.execute(
        """
        INSERT INTO supplier_cycles (id, language, opened_at, closed_at, status, updated_at)
        VALUES (?, 'ru', ?, ?, ?, ?)
        """,
        (
            cycle_id,
            _ago(opened_days),
            None if closed_days is None else _ago(closed_days),
            status,
            _ago(closed_days if closed_days is not None else opened_days),
        ),
    )
    connection.executemany(
        """
        INSERT INTO supplier_cycle_queries (cycle_id, language, query, position)
        VALUES (?, 'ru', ?, ?)
        """,
        [(cycle_id, query, position) for position, query in enumerate(queries, 1)],
    )


def _flow_run(
    connection: Connection,
    *,
    status: str,
    days: float | None,
) -> None:
    connection.execute(
        """
        INSERT INTO flow_runs (flow, started_at, finished_at, status)
        VALUES ('collect', ?, ?, ?)
        """,
        (_ago(300), None if days is None else _ago(days), status),
    )


def _query(
    connection: Connection,
    query: str,
    *,
    days: float = 181,
    attempts: int = 0,
    last_used_at: str | None = None,
) -> None:
    connection.execute(
        """
        INSERT INTO supplier_queries (
            language, query, status, attempts, last_used_at, created_at, updated_at
        ) VALUES ('ru', ?, 'active', ?, ?, ?, ?)
        """,
        (query, attempts, last_used_at, _ago(days), _ago(days)),
    )


def test_cleanup_deletes_only_old_rejected_and_failed_videos(tmp_path: Path) -> None:
    def fill(connection: Connection) -> None:
        _video(connection, "rejected-old", status="rejected", days=31)
        _video(connection, "failed-old", status="failed", days=31)
        _video(connection, "rejected-fresh", status="rejected", days=29)
        _video(connection, "approved-old", status="approved", days=31)
        _video(connection, "found-old", status="found", days=31)

    db_path = _seed(tmp_path, fill)

    deleted = cleanup(db_path, _NOW)

    assert deleted == 2
    assert _count(db_path, "videos") == 3


def test_cleanup_deletes_downloads_of_rejected_videos_first(tmp_path: Path) -> None:
    def fill(connection: Connection) -> None:
        _video(connection, "old", status="rejected", days=31)
        _download(connection, "old", "/content/general/ru/old.mp4")

    db_path = _seed(tmp_path, fill)

    cleanup(db_path, _NOW)

    assert _count(db_path, "videos") == 0
    assert _count(db_path, "downloads") == 0


def test_cleanup_deletes_a_delivered_download_with_its_video_and_stock(tmp_path: Path) -> None:
    sha = "a" * 64
    path = f"content/general/ru/{sha}.mp4"

    def fill(connection: Connection) -> None:
        _video(connection, "delivered", status="downloaded", days=181)
        _download(connection, "delivered", path, days=181, sha256=sha)
        _stock(connection, path, delivered_days=181)

    db_path = _seed(tmp_path, fill)

    cleanup(db_path, _NOW)

    assert _count(db_path, "videos") == 0
    assert _count(db_path, "downloads") == 0
    assert _count(db_path, "stock_items") == 0


def test_cleanup_matches_an_absolute_download_with_its_relative_stock(
    tmp_path: Path,
) -> None:
    sha = "b" * 64

    def fill(connection: Connection) -> None:
        _video(connection, "delivered", status="downloaded", days=181)
        _download(
            connection,
            "delivered",
            f"/app/app_data/content/general/ru/{sha}.mp4",
            days=181,
            sha256=sha,
        )
        _stock(connection, f"content/general/ru/{sha}.mp4", delivered_days=181)

    db_path = _seed(tmp_path, fill)

    cleanup(db_path, _NOW)

    assert _count(db_path, "videos") == 0
    assert _count(db_path, "downloads") == 0
    assert _count(db_path, "stock_items") == 0


def test_cleanup_keeps_an_undelivered_download_and_its_video(tmp_path: Path) -> None:
    def fill(connection: Connection) -> None:
        _video(connection, "not-delivered", status="downloaded", days=181)
        _download(connection, "not-delivered", "/content/general/ru/not.mp4", days=181)
        _stock(connection, "/content/general/ru/not.mp4", delivered_days=None)

    db_path = _seed(tmp_path, fill)

    cleanup(db_path, _NOW)

    assert _count(db_path, "videos") == 1
    assert _count(db_path, "downloads") == 1
    assert _count(db_path, "stock_items") == 1


def test_cleanup_keeps_a_freshly_delivered_download(tmp_path: Path) -> None:
    path = "/content/general/ru/fresh.mp4"

    def fill(connection: Connection) -> None:
        _video(connection, "fresh", status="downloaded", days=181)
        _download(connection, "fresh", path, days=181)
        _stock(connection, path, delivered_days=179)

    db_path = _seed(tmp_path, fill)

    cleanup(db_path, _NOW)

    assert _count(db_path, "videos") == 1
    assert _count(db_path, "downloads") == 1
    assert _count(db_path, "stock_items") == 1


def test_cleanup_keeps_stock_rows_of_pairs_over_the_batch_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(retention, "BATCH", 2)
    monkeypatch.setattr(retention, "MAX_BATCHES", 1)

    def fill(connection: Connection) -> None:
        for index in range(5):
            sha = f"{index:064x}"
            _video(
                connection,
                f"delivered-{index}",
                status="downloaded",
                days=181,
                author=f"author-{index}",
            )
            _download(
                connection,
                f"delivered-{index}",
                f"/app/app_data/content/general/ru/{sha}.mp4",
                days=181,
                sha256=sha,
            )
            _stock(connection, f"content/general/ru/{sha}.mp4", delivered_days=181)

    db_path = _seed(tmp_path, fill)

    cleanup(db_path, _NOW)

    assert _count(db_path, "videos") == 3
    assert _count(db_path, "downloads") == 3
    assert _count(db_path, "stock_items") == 3


def test_rejected_and_delivered_share_the_table_batch_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(retention, "BATCH", 2)
    monkeypatch.setattr(retention, "MAX_BATCHES", 2)

    def fill(connection: Connection) -> None:
        for index in range(4):
            _video(connection, f"rejected-{index}", status="rejected", days=31)
            _download(connection, f"rejected-{index}", f"/tmp/rejected-{index}.mp4")
        for index in range(2):
            sha = f"{index:064x}"
            _video(
                connection,
                f"delivered-{index}",
                status="downloaded",
                days=181,
                author=f"author-{index}",
            )
            _download(
                connection,
                f"delivered-{index}",
                f"/app/app_data/content/general/ru/{sha}.mp4",
                days=181,
                sha256=sha,
            )
            _stock(connection, f"content/general/ru/{sha}.mp4", delivered_days=181)

    db_path = _seed(tmp_path, fill)

    cleanup(db_path, _NOW)

    assert _count(db_path, "videos") == 2
    assert _count(db_path, "downloads") == 2
    assert _count(db_path, "stock_items") == 2


def test_cleanup_keeps_a_delivered_stock_row_while_its_file_exists(
    tmp_path: Path,
) -> None:
    present = "content/general/ru/present.mp4"
    missing = "content/general/ru/missing.mp4"

    def fill(connection: Connection) -> None:
        _stock(connection, present, delivered_days=181)
        _stock(connection, missing, delivered_days=181)

    db_path = _seed(tmp_path, fill)
    present_path = tmp_path / present
    present_path.parent.mkdir(parents=True)
    present_path.write_bytes(b"video")

    cleanup(db_path, _NOW)

    connection = connect(db_path)
    try:
        rows = connection.execute("SELECT path FROM stock_items ORDER BY path").fetchall()
    finally:
        connection.close()
    assert [str(row["path"]) for row in rows] == [present]


def test_cleanup_deletes_an_old_delivered_stock_row_without_downloads(tmp_path: Path) -> None:
    def fill(connection: Connection) -> None:
        _stock(connection, "/content/general/ru/gone.mp4", delivered_days=181)

    db_path = _seed(tmp_path, fill)

    cleanup(db_path, _NOW)

    assert _count(db_path, "stock_items") == 0


def test_cleanup_keeps_a_stock_row_without_delivery(tmp_path: Path) -> None:
    def fill(connection: Connection) -> None:
        _stock(connection, "/content/general/ru/waiting.mp4", delivered_days=None)

    db_path = _seed(tmp_path, fill)

    cleanup(db_path, _NOW)

    assert _count(db_path, "stock_items") == 1


def test_cleanup_deletes_an_old_closed_cycle_with_its_queries(tmp_path: Path) -> None:
    def fill(connection: Connection) -> None:
        _cycle(
            connection,
            1,
            status="closed",
            closed_days=91,
            queries=("первый", "второй"),
        )
        _cycle(connection, 2, status="analysed", closed_days=91, queries=("третий",))
        _cycle(connection, 3, status="closed", closed_days=89, queries=("свежий",))
        _cycle(connection, 4, status="open", opened_days=200, queries=("открытый",))

    db_path = _seed(tmp_path, fill)

    cleanup(db_path, _NOW)

    connection = connect(db_path)
    try:
        ids = [
            int(row["id"])
            for row in connection.execute("SELECT id FROM supplier_cycles ORDER BY id").fetchall()
        ]
        cycle_queries = [
            str(row["query"])
            for row in connection.execute(
                "SELECT query FROM supplier_cycle_queries ORDER BY cycle_id, position"
            ).fetchall()
        ]
    finally:
        connection.close()
    assert ids == [3, 4]
    assert cycle_queries == ["свежий", "открытый"]


def test_cleanup_limits_old_cycle_query_rows_not_cycles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(retention, "BATCH", 2)
    monkeypatch.setattr(retention, "MAX_BATCHES", 1)

    def fill(connection: Connection) -> None:
        _cycle(connection, 1, status="closed", closed_days=91, queries=("a", "b", "c"))

    db_path = _seed(tmp_path, fill)

    cleanup(db_path, _NOW)

    connection = connect(db_path)
    try:
        cycles = connection.execute("SELECT id FROM supplier_cycles").fetchall()
        queries = connection.execute("SELECT query FROM supplier_cycle_queries").fetchall()
    finally:
        connection.close()
    assert [int(row["id"]) for row in cycles] == [1]
    assert len(queries) == 1


def test_cleanup_deletes_finished_flow_runs_but_not_a_running_one(tmp_path: Path) -> None:
    def fill(connection: Connection) -> None:
        _flow_run(connection, status="done", days=31)
        _flow_run(connection, status="failed", days=40)
        _flow_run(connection, status="running", days=None)

    db_path = _seed(tmp_path, fill)

    cleanup(db_path, _NOW)

    assert _count(db_path, "flow_runs") == 1


def test_cleanup_deletes_unused_queries_but_keeps_protected_ones(tmp_path: Path) -> None:
    def fill(connection: Connection) -> None:
        _query(connection, "unused-old", days=181)
        _query(connection, "unused-fresh", days=179)
        _query(connection, "used", days=181, attempts=1)
        _query(connection, "used-anyway", days=181, last_used_at=_ago(181))
        _query(connection, "in-open-cycle", days=181)
        _cycle(connection, 1, status="open", opened_days=200, queries=("in-open-cycle",))

    db_path = _seed(tmp_path, fill)

    cleanup(db_path, _NOW)

    connection = connect(db_path)
    try:
        rows = connection.execute("SELECT query FROM supplier_queries ORDER BY query").fetchall()
    finally:
        connection.close()
    assert [str(row["query"]) for row in rows] == [
        "in-open-cycle",
        "unused-fresh",
        "used",
        "used-anyway",
    ]


def test_cleanup_is_idempotent(tmp_path: Path) -> None:
    def fill(connection: Connection) -> None:
        _video(connection, "old", status="rejected", days=31)

    db_path = _seed(tmp_path, fill)

    assert cleanup(db_path, _NOW) == 1
    assert cleanup(db_path, _NOW) == 0


def test_cleanup_leaves_legacy_uniq_attempts_untouched(tmp_path: Path) -> None:
    def fill(connection: Connection) -> None:
        connection.execute(
            """
            INSERT INTO uniq_attempts (
                profile_id, source_path, copy_index, attempt, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("profile_1", "source.mp4", 1, 1, "passed", _ago(30)),
        )

    db_path = _seed(tmp_path, fill)

    cleanup(db_path, _NOW)

    assert _count(db_path, "uniq_attempts") == 1
    assert not hasattr(retention, "uniq_retention")


def test_cleanup_if_due_skips_the_same_day(tmp_path: Path) -> None:
    db_path = _seed(tmp_path, lambda connection: None)

    assert cleanup_if_due(db_path, _NOW) == 0

    def fill(connection: Connection) -> None:
        _video(connection, "old", status="rejected", days=31)

    connection = connect(db_path)
    try:
        fill(connection)
        connection.commit()
    finally:
        connection.close()

    assert cleanup_if_due(db_path, _NOW + timedelta(hours=1)) == 0
    assert _count(db_path, "videos") == 1


def test_cleanup_if_due_rewrites_an_unparsable_stamp(tmp_path: Path) -> None:
    def fill(connection: Connection) -> None:
        _video(connection, "old", status="rejected", days=31)
        connection.execute(
            "INSERT INTO runtime_state (id, last_cleanup_at, updated_at) VALUES (1, ?, ?)",
            ("not-a-time", _ago(2)),
        )

    db_path = _seed(tmp_path, fill)

    assert cleanup_if_due(db_path, _NOW) == 1
    assert _count(db_path, "videos") == 0

    connection = connect(db_path)
    try:
        row = connection.execute(
            "SELECT last_cleanup_at FROM runtime_state WHERE id = 1"
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    assert row["last_cleanup_at"] == _NOW.isoformat()


def test_cleanup_if_due_runs_after_a_day(tmp_path: Path) -> None:
    db_path = _seed(tmp_path, lambda connection: None)
    cleanup_if_due(db_path, _NOW)

    connection = connect(db_path)
    try:
        _video(connection, "old", status="rejected", days=31)
        connection.commit()
    finally:
        connection.close()

    assert cleanup_if_due(db_path, _NOW + timedelta(hours=25)) == 1
    assert _count(db_path, "videos") == 0


def test_cleanup_if_due_writes_the_stamp_and_cleanup_keeps_it(tmp_path: Path) -> None:
    db_path = _seed(tmp_path, lambda connection: None)
    cleanup_if_due(db_path, _NOW)

    connection = connect(db_path)
    try:
        stamped = connection.execute(
            "SELECT last_cleanup_at FROM runtime_state WHERE id = 1"
        ).fetchone()
    finally:
        connection.close()
    assert stamped is not None
    assert stamped["last_cleanup_at"] == _NOW.isoformat()

    cleanup(db_path, _NOW + timedelta(hours=2))

    connection = connect(db_path)
    try:
        after = connection.execute(
            "SELECT last_cleanup_at FROM runtime_state WHERE id = 1"
        ).fetchone()
    finally:
        connection.close()
    assert after is not None
    assert after["last_cleanup_at"] == _NOW.isoformat()


def test_cleanup_if_due_without_a_database_returns_zero(tmp_path: Path) -> None:
    db_path = tmp_path / _DB

    assert cleanup_if_due(db_path, _NOW) == 0
    assert db_path.is_file() is False


@pytest.mark.parametrize(
    "error",
    [DatabaseError("locked"), SupplierError("busy")],
    ids=["database", "supplier"],
)
def test_cleanup_safely_returns_zero_on_a_failure(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    def fail(*args: object) -> int:
        raise error

    monkeypatch.setattr(retention, "cleanup_if_due", fail)

    assert retention.cleanup_safely(Path("unused.sqlite3"), _NOW) == 0


def test_failed_cleanup_rolls_back_and_keeps_the_stamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fill(connection: Connection) -> None:
        _video(connection, "old", status="rejected", days=31)
        connection.execute(
            "INSERT INTO runtime_state (id, last_cleanup_at, updated_at) VALUES (1, ?, ?)",
            (_ago(2), _ago(2)),
        )

    db_path = _seed(tmp_path, fill)

    def broken(connection: Connection, now: datetime, _db_path: Path) -> int:
        connection.execute("DELETE FROM videos")
        raise DatabaseError("boom")

    monkeypatch.setattr(retention, "_cleanup", broken)

    with pytest.raises(DatabaseError, match="boom"):
        cleanup_if_due(db_path, _NOW)

    assert _count(db_path, "videos") == 1
    connection = connect(db_path)
    try:
        row = connection.execute(
            "SELECT last_cleanup_at FROM runtime_state WHERE id = 1"
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    assert row["last_cleanup_at"] == _ago(2)


def test_cleanup_stops_at_the_batch_limit(tmp_path: Path) -> None:
    total = retention.BATCH * retention.MAX_BATCHES + 10

    def fill(connection: Connection) -> None:
        connection.executemany(
            """
            INSERT INTO videos (
                video_id, language, url, author, query, description, status,
                discovered_at, updated_at
            ) VALUES (?, 'ru', ?, 'author', 'query', 'описание', 'rejected', ?, ?)
            """,
            [
                (f"old-{index}", f"https://example.test/{index}", _ago(31), _ago(31))
                for index in range(total)
            ],
        )

    db_path = _seed(tmp_path, fill)

    deleted = cleanup(db_path, _NOW)

    assert deleted == retention.BATCH * retention.MAX_BATCHES
    assert _count(db_path, "videos") == 10
