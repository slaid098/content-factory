"""Retention against PostgreSQL: the LIKE pattern is a bound parameter.

SQLite accepts a literal ``%`` in a statement, while psycopg reads it as a
placeholder, so the SQLite unit suite cannot catch the defect. These tests
exercise both delivered-pair statements on the backend production uses.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from content_factory.db.connection import connect
from content_factory.schemas.database.port import Connection
from content_factory.services.supplier.retention import cleanup

_NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)


def _ago(days: float) -> str:
    return (_NOW - timedelta(days=days)).isoformat()


def _seed(db_path: Path, fill: Callable[[Connection], None]) -> None:
    connection = connect(db_path)
    try:
        fill(connection)
        connection.commit()
    finally:
        connection.close()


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
    status: str,
    days: float,
) -> None:
    connection.execute(
        """
        INSERT INTO videos (
            video_id, language, url, author, query, description, status,
            discovered_at, updated_at
        ) VALUES (?, 'ru', ?, 'author', 'query', 'описание', ?, ?, ?)
        """,
        (
            video_id,
            f"https://example.test/{video_id}",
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
    days: float,
    sha256: str,
) -> None:
    connection.execute(
        """
        INSERT INTO downloads (video_id, sha256, path, size, downloaded_at)
        VALUES (?, ?, ?, 5, ?)
        """,
        (video_id, sha256, path, _ago(days)),
    )


def _stock(
    connection: Connection,
    path: str,
    *,
    delivered_days: float,
) -> None:
    connection.execute(
        """
        INSERT INTO stock_items (
            path, language, niche, size, created_at, delivered_at
        ) VALUES (?, 'ru', 'general', 5, ?, ?)
        """,
        (path, _ago(300), _ago(delivered_days)),
    )


def test_cleanup_deletes_an_old_delivered_pair(pg: Path) -> None:
    sha = "a" * 64
    stock_path = f"content/general/ru/{sha}.mp4"

    def fill(connection: Connection) -> None:
        _video(connection, "delivered", status="downloaded", days=181)
        _download(
            connection,
            "delivered",
            f"/app/app_data/{stock_path}",
            days=181,
            sha256=sha,
        )
        _stock(connection, stock_path, delivered_days=181)

    _seed(pg, fill)

    deleted = cleanup(pg, _NOW)

    assert deleted == 3
    assert _count(pg, "videos") == 0
    assert _count(pg, "downloads") == 0
    assert _count(pg, "stock_items") == 0
    assert (pg.parent.parent / stock_path).exists() is False


def test_cleanup_keeps_a_delivered_stock_file_that_still_exists(pg: Path) -> None:
    sha = "b" * 64
    stock_path = f"content/general/ru/{sha}.mp4"

    def fill(connection: Connection) -> None:
        _video(connection, "delivered", status="downloaded", days=181)
        _download(
            connection,
            "delivered",
            f"/app/app_data/{stock_path}",
            days=181,
            sha256=sha,
        )
        _stock(connection, stock_path, delivered_days=181)

    _seed(pg, fill)
    present = pg.parent.parent / stock_path
    present.parent.mkdir(parents=True)
    present.write_bytes(b"video")

    deleted = cleanup(pg, _NOW)

    assert deleted == 2
    assert _count(pg, "videos") == 0
    assert _count(pg, "downloads") == 0
    assert _count(pg, "stock_items") == 1


def test_cleanup_deletes_an_old_delivered_stock_row_without_a_download(pg: Path) -> None:
    _seed(
        pg,
        lambda connection: _stock(
            connection,
            "content/general/ru/gone.mp4",
            delivered_days=181,
        ),
    )

    assert cleanup(pg, _NOW) == 1
    assert _count(pg, "stock_items") == 0
