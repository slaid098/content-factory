"""SQLite stock index: upsert, prune, availability and delivery history."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from importlib import import_module
from pathlib import Path

import pytest

from content_factory.db.connection import connect
from content_factory.db.manifest import ORIGIN_GENERATION, ORIGIN_LEGACY, ensure_content
from content_factory.db.stock import (
    count_ready,
    delete_uniqueization,
    get_uniqueization,
    list_available,
    load_uniqueization,
    mark_delivered,
    move_profile_stock_row,
    prune_missing,
    upsert_item,
    upsert_items,
    upsert_uniqueization,
)
from content_factory.db.titles import save_title
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.stock.layout import StockFile
from content_factory.schemas.stock.uniqueization import StockUniqueization

_NOW = "2026-05-01T12:00:00+00:00"
_DELIVERED_AT = "2026-05-02T12:00:00+00:00"

_LEGACY_SCHEMA = """
CREATE TABLE stock_items (
    path TEXT PRIMARY KEY,
    language TEXT NOT NULL,
    niche TEXT NOT NULL,
    profile_id TEXT,
    size INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    request_id TEXT
)
"""


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "db" / "db.sqlite3"


@pytest.fixture
def connection(db_path: Path) -> Iterator[Connection]:
    connection = connect(db_path)
    yield connection
    connection.close()


def _item(
    path: str,
    *,
    language: str = "ru",
    niche: str = "dating",
    profile_id: str | None = "dating/profile_1",
    content_type: ContentType = ContentType.VIDEO,
) -> StockFile:
    return StockFile(niche, language, Path(path), profile_id, content_type)


def _row(connection: Connection, path: str) -> tuple[object, ...]:
    row = connection.execute(
        """
        SELECT language, niche, profile_id, size, created_at, delivered_at, request_id
        FROM stock_items WHERE path = ?
        """,
        (path,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def _content_id(connection: Connection, path: str) -> str | None:
    row = connection.execute(
        "SELECT content_id FROM stock_items WHERE path = ?",
        (path,),
    ).fetchone()
    assert row is not None
    value = row["content_id"]
    return None if value is None else str(value)


def _manifest(connection: Connection, path: str) -> tuple[object, ...] | None:
    row = connection.execute(
        """
        SELECT content_id, asset_sha256, profile_id, profile_type, method, theme,
               language, content_type, origin, created_at, expires_at, data
        FROM content_manifest WHERE path = ?
        """,
        (path,),
    ).fetchone()
    return None if row is None else tuple(row)


def test_upsert_item_inserts_a_row_with_relative_path(connection: Connection) -> None:
    try:
        upsert_item(connection, _item("content/dating/ru/a.mp4"), 42, _NOW)

        assert _row(connection, "content/dating/ru/a.mp4") == (
            "ru",
            "dating",
            "dating/profile_1",
            42,
            _NOW,
            None,
            None,
        )
    finally:
        connection.close()


def test_upsert_item_updates_disk_fields_and_keeps_delivery_history(connection: Connection) -> None:
    try:
        path = "content/dating/ru/a.mp4"
        upsert_item(connection, _item(path), 42, _NOW)
        mark_delivered(connection, [path], "request-1", _DELIVERED_AT)
        upsert_item(connection, _item(path, profile_id=None), 99, "2026-06-01T00:00:00+00:00")

        assert _row(connection, path) == (
            "ru",
            "dating",
            "dating/profile_1",
            99,
            _NOW,
            _DELIVERED_AT,
            "request-1",
        )
    finally:
        connection.close()


def test_upsert_items_is_idempotent_and_keeps_one_row_per_path(connection: Connection) -> None:
    try:
        rows = [
            (_item("content/general/ru/a.mp4", niche="general"), 1, _NOW),
            (_item("content/general/ru/b.mp4", niche="general"), 2, _NOW),
        ]
        upsert_items(connection, rows)
        upsert_items(connection, rows)

        count = connection.execute("SELECT COUNT(*) FROM stock_items").fetchone()
        assert count is not None and count[0] == 2
    finally:
        connection.close()


def test_prune_missing_removes_only_undelivered_absent_rows(connection: Connection) -> None:
    try:
        rows = [
            (_item("content/general/ru/keep.mp4", niche="general"), 1, _NOW),
            (_item("content/general/ru/delivered.mp4", niche="general"), 1, _NOW),
            (_item("content/general/ru/gone.mp4", niche="general"), 1, _NOW),
        ]
        upsert_items(connection, rows)
        mark_delivered(
            connection,
            ["content/general/ru/delivered.mp4"],
            "request-1",
            _DELIVERED_AT,
        )

        removed = prune_missing(connection, {"content/general/ru/keep.mp4"})

        assert removed == 1
        paths = [
            str(row[0])
            for row in connection.execute("SELECT path FROM stock_items ORDER BY path").fetchall()
        ]
        assert paths == [
            "content/general/ru/delivered.mp4",
            "content/general/ru/keep.mp4",
        ]
    finally:
        connection.close()


def test_list_available_filters_language_and_delivered_rows_in_path_order(
    connection: Connection,
) -> None:
    try:
        rows = [
            (_item("content/general/ru/b.mp4", niche="general"), 1, _NOW),
            (_item("content/dating/ru/a.mp4"), 1, _NOW),
            (_item("content/general/en/c.mp4", language="en", niche="general"), 1, _NOW),
            (_item("content/general/ru/done.mp4", niche="general"), 1, _NOW),
        ]
        upsert_items(connection, rows)
        mark_delivered(
            connection,
            ["content/general/ru/done.mp4"],
            "request-1",
            _DELIVERED_AT,
        )

        assert list_available(connection, "ru") == [
            ("content/dating/ru/a.mp4", "dating/profile_1"),
            ("content/general/ru/b.mp4", "dating/profile_1"),
        ]
        assert list_available(connection, "de") == []
    finally:
        connection.close()


def test_list_available_filters_by_profile_id(connection: Connection) -> None:
    try:
        rows = [
            (_item("content/dating/ru/a.mp4"), 1, _NOW),
            (_item("content/dating/ru/b.mp4", profile_id="dating/profile_2"), 1, _NOW),
            (_item("content/dating/ru/c.mp4", profile_id=None), 1, _NOW),
        ]
        upsert_items(connection, rows)

        assert list_available(connection, "ru", profile_id="dating/profile_1") == [
            ("content/dating/ru/a.mp4", "dating/profile_1"),
        ]
        assert list_available(connection, "ru", profile_id="dating/missing") == []
    finally:
        connection.close()


def test_list_available_filters_by_niche(connection: Connection) -> None:
    try:
        rows = [
            (_item("content/general/ru/a.mp4", niche="general", profile_id=None), 1, _NOW),
            (_item("content/dating/ru/b.mp4"), 1, _NOW),
            (_item("content/auto-parts/ru/c.mp4", niche="auto-parts", profile_id=None), 1, _NOW),
        ]
        upsert_items(connection, rows)

        assert list_available(connection, "ru", niche="general") == [
            ("content/general/ru/a.mp4", None),
        ]
        assert list_available(connection, "ru", niche="auto-parts") == [
            ("content/auto-parts/ru/c.mp4", None),
        ]
    finally:
        connection.close()


def test_list_available_unassigned_only_skips_profile_rows(connection: Connection) -> None:
    try:
        rows = [
            (_item("content/general/ru/a.mp4", niche="general", profile_id=None), 1, _NOW),
            (_item("content/general/ru/b.mp4", niche="general"), 1, _NOW),
            (_item("content/dating/ru/c.mp4", profile_id=None), 1, _NOW),
        ]
        upsert_items(connection, rows)

        assert list_available(connection, "ru", unassigned_only=True) == [
            ("content/dating/ru/c.mp4", None),
            ("content/general/ru/a.mp4", None),
        ]
    finally:
        connection.close()


def test_list_available_combines_niche_and_unassigned_filters(connection: Connection) -> None:
    try:
        rows = [
            (_item("content/general/ru/a.mp4", niche="general", profile_id=None), 1, _NOW),
            (_item("content/general/ru/b.mp4", niche="general"), 1, _NOW),
            (_item("content/dating/ru/c.mp4", profile_id=None), 1, _NOW),
        ]
        upsert_items(connection, rows)

        assert list_available(connection, "ru", niche="general", unassigned_only=True) == [
            ("content/general/ru/a.mp4", None),
        ]
    finally:
        connection.close()


def test_count_ready_plain_counts_only_available_rows(
    connection: Connection,
    db_path: Path,
) -> None:
    try:
        rows = [
            (_item("content/dating/ru/a.mp4"), 1, _NOW),
            (_item("content/dating/ru/b.mp4"), 1, _NOW),
            (_item("content/dating/ru/c.mp4"), 1, _NOW),
            (_item("content/dating/ru/d.mp4", profile_id=None), 1, _NOW),
            (
                _item("content/general/ru/e.mp4", niche="general", profile_id="general/profile_2"),
                1,
                _NOW,
            ),
        ]
        upsert_items(connection, rows)
        mark_delivered(connection, ["content/dating/ru/c.mp4"], "request-1", _DELIVERED_AT)

        assert count_ready(connection, db_path, "dating/profile_1", needs_title=False) == 2
        assert count_ready(connection, db_path, "missing/profile", needs_title=False) == 0
    finally:
        connection.close()


def test_count_ready_requires_a_non_empty_title_for_generated_videos(
    connection: Connection,
    db_path: Path,
) -> None:
    try:
        rows = [
            (_item("content/dating/ru/a.mp4"), 1, _NOW),
            (_item("content/dating/ru/b.mp4"), 1, _NOW),
            (_item("content/dating/ru/c.mp4"), 1, _NOW),
        ]
        upsert_items(connection, rows)
        save_title(connection, "a", "Название файла a", "название a", _NOW)
        save_title(connection, "b", "   ", "пустое", _NOW)

        assert count_ready(connection, db_path, "dating/profile_1", needs_title=True) == 1
        assert count_ready(connection, db_path, "dating/profile_1", needs_title=False) == 3
    finally:
        connection.close()


def test_count_ready_of_ten_videos_without_titles_is_zero(
    connection: Connection,
    db_path: Path,
) -> None:
    try:
        upsert_items(
            connection,
            [(_item(f"content/dating/ru/{index:02}.mp4"), 1, _NOW) for index in range(10)],
        )

        assert count_ready(connection, db_path, "dating/profile_1", needs_title=True) == 0
    finally:
        connection.close()


def test_count_ready_does_not_require_titles_for_photos(
    connection: Connection,
    db_path: Path,
) -> None:
    try:
        rows = [
            (_item("content/dating/ru/a.jpg", content_type=ContentType.PHOTO), 1, _NOW),
            (_item("content/dating/ru/b.jpg", content_type=ContentType.PHOTO), 1, _NOW),
        ]
        upsert_items(connection, rows)

        assert (
            count_ready(
                connection,
                db_path,
                "dating/profile_1",
                needs_title=False,
                content_type=ContentType.PHOTO,
            )
            == 2
        )
    finally:
        connection.close()


def test_count_ready_grows_when_a_video_gets_a_title(
    connection: Connection,
    db_path: Path,
) -> None:
    try:
        upsert_item(connection, _item("content/dating/ru/a.mp4"), 1, _NOW)

        assert count_ready(connection, db_path, "dating/profile_1", needs_title=True) == 0
        save_title(connection, "a", "Название файла a", "название a", _NOW)
        assert count_ready(connection, db_path, "dating/profile_1", needs_title=True) == 1
    finally:
        connection.close()


def test_count_ready_separates_types_and_skips_delivered_rows(
    connection: Connection,
    db_path: Path,
) -> None:
    try:
        rows = [
            (_item("content/dating/ru/a.mp4"), 1, _NOW),
            (_item("content/dating/ru/b.mp4"), 1, _NOW),
            (_item("content/dating/ru/c.jpg", content_type=ContentType.PHOTO), 1, _NOW),
            (_item("content/dating/ru/d.jpg", content_type=ContentType.PHOTO), 1, _NOW),
        ]
        upsert_items(connection, rows)
        mark_delivered(
            connection,
            ["content/dating/ru/b.mp4", "content/dating/ru/d.jpg"],
            "request-1",
            _DELIVERED_AT,
        )

        assert count_ready(connection, db_path, "dating/profile_1", needs_title=False) == 1
        assert (
            count_ready(
                connection,
                db_path,
                "dating/profile_1",
                needs_title=False,
                content_type=ContentType.PHOTO,
            )
            == 1
        )
    finally:
        connection.close()


def test_mark_delivered_records_the_request_of_every_path(connection: Connection) -> None:
    try:
        rows = [
            (_item("content/general/ru/a.mp4", niche="general"), 1, _NOW),
            (_item("content/general/ru/b.mp4", niche="general"), 1, _NOW),
        ]
        upsert_items(connection, rows)

        mark_delivered(
            connection,
            ["content/general/ru/a.mp4", "content/general/ru/b.mp4"],
            "request-2",
            _DELIVERED_AT,
        )

        for path in ("content/general/ru/a.mp4", "content/general/ru/b.mp4"):
            assert _row(connection, path)[5:] == (_DELIVERED_AT, "request-2")
    finally:
        connection.close()


def test_upsert_item_stores_the_content_type(connection: Connection) -> None:
    try:
        upsert_item(
            connection,
            _item("content/dating/ru/a.jpg", content_type=ContentType.PHOTO),
            42,
            _NOW,
        )

        row = connection.execute(
            "SELECT content_type FROM stock_items WHERE path = ?",
            ("content/dating/ru/a.jpg",),
        ).fetchone()
        assert row[0] == "photo"
    finally:
        connection.close()


def test_list_available_filters_by_content_type(connection: Connection) -> None:
    try:
        rows = [
            (_item("content/dating/ru/a.mp4"), 1, _NOW),
            (
                _item("content/dating/ru/b.jpg", content_type=ContentType.PHOTO),
                1,
                _NOW,
            ),
        ]
        upsert_items(connection, rows)

        assert list_available(connection, "ru") == [
            ("content/dating/ru/a.mp4", "dating/profile_1"),
        ]
        assert list_available(connection, "ru", content_type=ContentType.PHOTO) == [
            ("content/dating/ru/b.jpg", "dating/profile_1"),
        ]
    finally:
        connection.close()


def test_migration_adds_content_type_to_a_legacy_table(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as legacy:
        legacy.execute(_LEGACY_SCHEMA)
        legacy.execute(
            """
            INSERT INTO stock_items (path, language, niche, profile_id, size, created_at)
            VALUES (?, ?, ?, NULL, 1, ?)
            """,
            ("content/general/ru/a.mp4", "ru", "general", _NOW),
        )
        legacy.commit()

    connection = connect(db_path)
    try:
        row = connection.execute(
            "SELECT content_type FROM stock_items WHERE path = ?",
            ("content/general/ru/a.mp4",),
        ).fetchone()
        assert row[0] == "video"
    finally:
        connection.close()


def test_initial_migration_is_idempotent(tmp_path: Path) -> None:
    migration = import_module("content_factory.db.migrations.0001_initial")
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        migration.apply(connection)
        migration.apply(connection)
        connection.commit()
    finally:
        connection.close()


def test_initial_migration_indexes_language_and_content_type(connection: Connection) -> None:
    indexes = connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
    names = {str(row[0]) for row in indexes}
    sql_row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE name = ?",
        ("idx_stock_items_language_type_delivered",),
    ).fetchone()

    assert "idx_stock_items_language_delivered" not in names
    assert sql_row is not None
    assert "content_type" in str(sql_row[0])


def _uniqueization(
    path: str = "content/dating/ru/a.mp4",
    *,
    copy_id: str = "a" * 64,
    created_at: str = _NOW,
) -> StockUniqueization:
    return StockUniqueization(
        path=path,
        copy_id=copy_id,
        source_sha256="b" * 64,
        copy_index=1,
        copy_sha256="c" * 64,
        engine_version="0.2.0",
        recipe_version="recipe-1",
        seed=17,
        effects=[{"name": "grain", "opacity": 0.1}],
        qc={"passed": True, "checks": {"frames": 12}},
        created_at=created_at,
    )


def test_uniqueization_round_trips_opaque_engine_documents(
    connection: Connection,
    db_path: Path,
) -> None:
    try:
        upsert_uniqueization(connection, _uniqueization())
        connection.commit()

        stored = get_uniqueization(connection, "content/dating/ru/a.mp4")
        loaded = load_uniqueization(db_path, ["content/dating/ru/a.mp4"])
    finally:
        connection.close()

    assert stored is not None
    assert stored.effects == [{"name": "grain", "opacity": 0.1}]
    assert stored.qc == {"passed": True, "checks": {"frames": 12}}
    assert loaded == {"content/dating/ru/a.mp4": stored}


def test_repeated_uniqueization_keeps_one_row_and_its_created_at(
    connection: Connection,
) -> None:
    try:
        upsert_uniqueization(connection, _uniqueization())
        upsert_uniqueization(
            connection,
            _uniqueization(created_at="2026-06-01T00:00:00+00:00"),
        )
        connection.commit()

        count = connection.execute("SELECT COUNT(*) FROM stock_uniqueization").fetchone()
        stored = get_uniqueization(connection, "content/dating/ru/a.mp4")
    finally:
        connection.close()

    assert count is not None and count[0] == 1
    assert stored is not None
    assert stored.created_at == _NOW


def test_same_copy_id_follows_a_republished_stock_path(connection: Connection) -> None:
    try:
        upsert_uniqueization(connection, _uniqueization())
        upsert_uniqueization(
            connection,
            _uniqueization("content/dating/ru/b.mp4"),
        )
        connection.commit()

        rows = connection.execute("SELECT path, copy_id FROM stock_uniqueization").fetchall()
    finally:
        connection.close()

    assert [(str(row[0]), str(row[1])) for row in rows] == [("content/dating/ru/b.mp4", "a" * 64)]


def test_prune_missing_removes_orphan_metadata_and_keeps_delivered(
    connection: Connection,
) -> None:
    try:
        rows = [
            (_item("content/dating/ru/keep.mp4"), 1, _NOW),
            (_item("content/dating/ru/delivered.mp4"), 1, _NOW),
            (_item("content/dating/ru/gone.mp4"), 1, _NOW),
        ]
        upsert_items(connection, rows)
        mark_delivered(
            connection,
            ["content/dating/ru/delivered.mp4"],
            "request-1",
            _DELIVERED_AT,
        )
        upsert_uniqueization(connection, _uniqueization("content/dating/ru/keep.mp4"))
        upsert_uniqueization(
            connection,
            _uniqueization("content/dating/ru/delivered.mp4", copy_id="d" * 64),
        )
        upsert_uniqueization(
            connection,
            _uniqueization("content/dating/ru/gone.mp4", copy_id="e" * 64),
        )
        connection.commit()

        removed = prune_missing(connection, {"content/dating/ru/keep.mp4"})
        connection.commit()
        paths = [
            str(row[0])
            for row in connection.execute(
                "SELECT path FROM stock_uniqueization ORDER BY path"
            ).fetchall()
        ]
    finally:
        connection.close()

    assert removed == 1
    assert paths == [
        "content/dating/ru/delivered.mp4",
        "content/dating/ru/keep.mp4",
    ]


def test_delete_uniqueization_is_idempotent(connection: Connection) -> None:
    try:
        upsert_uniqueization(connection, _uniqueization())
        delete_uniqueization(connection, "content/dating/ru/a.mp4")
        delete_uniqueization(connection, "content/dating/ru/a.mp4")
        connection.commit()

        row = connection.execute("SELECT COUNT(*) FROM stock_uniqueization").fetchone()
    finally:
        connection.close()

    assert row is not None and row[0] == 0


def test_load_uniqueization_returns_empty_without_database(tmp_path: Path) -> None:
    assert load_uniqueization(tmp_path / "missing" / "db.sqlite3", ["content/a.mp4"]) == {}


def test_prune_keeps_metadata_of_a_file_the_scan_missed(
    connection: Connection,
    tmp_path: Path,
) -> None:
    path = "content/dating/ru/race.mp4"
    media = tmp_path / path
    media.parent.mkdir(parents=True)
    media.write_bytes(b"race")
    try:
        upsert_uniqueization(connection, _uniqueization(path))
        connection.commit()

        prune_missing(connection, set(), data_dir=tmp_path)
        connection.commit()

        assert get_uniqueization(connection, path) is not None
    finally:
        connection.close()


def test_upsert_item_links_the_manifest_identity_once(connection: Connection) -> None:
    path = "content/dating/ru/manifest.mp4"
    try:
        manifest = ensure_content(
            connection,
            path,
            asset_sha256="d" * 64,
            profile_id="dating/profile_1",
            profile_type="shorts",
            method="generation",
            theme="dating",
            language="ru",
            content_type="video",
            origin=ORIGIN_GENERATION,
            data={"run_id": "run-1"},
            created_at=_NOW,
        )

        upsert_item(connection, _item(path), 42, _NOW)
        assert _content_id(connection, path) == manifest.content_id

        upsert_item(connection, _item(path, profile_id=None), 43, "2026-06-01T00:00:00+00:00")
        assert _content_id(connection, path) == manifest.content_id
    finally:
        connection.close()


def test_upsert_item_never_replaces_a_stored_content_id(connection: Connection) -> None:
    path = "content/dating/ru/stored.mp4"
    stored = "11111111-1111-4111-8111-111111111111"
    try:
        upsert_item(connection, _item(path), 1, _NOW)
        connection.execute(
            "UPDATE stock_items SET content_id = ? WHERE path = ?",
            (stored, path),
        )
        ensure_content(
            connection,
            path,
            asset_sha256="e" * 64,
            theme="dating",
            language="ru",
            content_type="video",
            origin=ORIGIN_LEGACY,
            data={"legacy": True},
            created_at=_NOW,
        )

        upsert_item(connection, _item(path), 2, "2026-06-01T00:00:00+00:00")

        assert _content_id(connection, path) == stored
    finally:
        connection.close()


def test_move_profile_stock_row_moves_the_manifest_path_and_keeps_the_id(
    connection: Connection,
) -> None:
    old = "content/dating/ru/a.mp4"
    new = "content/general/ru/a.mp4"
    try:
        manifest = ensure_content(
            connection,
            old,
            asset_sha256="f" * 64,
            profile_id="dating/profile_1",
            profile_type="shorts",
            method="generation",
            theme="dating",
            language="ru",
            content_type="video",
            origin=ORIGIN_GENERATION,
            data={"run_id": "run-1"},
            created_at=_NOW,
        )
        upsert_item(connection, _item(old), 1, _NOW)

        move_profile_stock_row(connection, old, new, "general/profile_1")

        assert _content_id(connection, new) == manifest.content_id
        moved = _manifest(connection, new)
        assert moved is not None
        assert moved[0] == manifest.content_id
        assert _manifest(connection, old) is None
    finally:
        connection.close()


def test_prune_missing_does_not_delete_manifests(connection: Connection) -> None:
    path = "content/dating/ru/gone.mp4"
    try:
        manifest = ensure_content(
            connection,
            path,
            asset_sha256="g" * 64,
            theme="dating",
            language="ru",
            content_type="video",
            origin=ORIGIN_LEGACY,
            data={"legacy": True},
            created_at=_NOW,
        )
        upsert_item(connection, _item(path), 1, _NOW)

        assert prune_missing(connection, set()) == 1

        stored = _manifest(connection, path)
        assert stored is not None
        assert stored[0] == manifest.content_id
    finally:
        connection.close()
