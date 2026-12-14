"""Import of a SQLite file into the configured database."""

from __future__ import annotations

import sqlite3
from importlib import import_module
from pathlib import Path

import pytest

from content_factory.db.connection import connect, db_exists
from content_factory.db.import_sqlite import _BATCH_SIZE, import_sqlite, main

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
);
CREATE TABLE stock_uniqueization (
    path TEXT PRIMARY KEY,
    copy_id TEXT NOT NULL UNIQUE,
    source_sha256 TEXT NOT NULL,
    copy_index INTEGER NOT NULL,
    copy_sha256 TEXT NOT NULL,
    engine_version TEXT NOT NULL,
    recipe_version TEXT NOT NULL,
    seed INTEGER NOT NULL,
    effects TEXT NOT NULL,
    qc TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE titles (
    sha256 TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    norm TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE step_settings (
    profile_id TEXT NOT NULL,
    step TEXT NOT NULL,
    mode TEXT NOT NULL,
    target INTEGER NOT NULL DEFAULT 0,
    refill_at INTEGER NOT NULL DEFAULT 0,
    photo_target INTEGER NOT NULL DEFAULT 0,
    photo_refill_at INTEGER NOT NULL DEFAULT 0,
    "limit" INTEGER NOT NULL DEFAULT 1,
    max_errors INTEGER NOT NULL DEFAULT 3,
    max_idle_ticks INTEGER NOT NULL DEFAULT 6,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, step)
);
CREATE TABLE step_state (
    profile_id TEXT NOT NULL,
    step TEXT NOT NULL,
    error_streak INTEGER NOT NULL DEFAULT 0,
    idle_ticks INTEGER NOT NULL DEFAULT 0,
    last_tick_at TEXT,
    last_success_at TEXT,
    last_progress_at TEXT,
    tripped_at TEXT,
    trip_reason TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, step)
);
CREATE TABLE runtime_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_production_at TEXT,
    captcha_blocked_until TEXT,
    captcha_streak INTEGER NOT NULL DEFAULT 0,
    zero_runs INTEGER NOT NULL DEFAULT 0,
    last_alert_at TEXT,
    last_alert_kind TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE alert_cooldowns (
    kind TEXT PRIMARY KEY,
    sent_at TEXT NOT NULL
);
CREATE TABLE videos (
    video_id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    author TEXT NOT NULL,
    query TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'found',
    discovered_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE downloads (
    video_id TEXT PRIMARY KEY REFERENCES videos(video_id),
    sha256 TEXT NOT NULL UNIQUE,
    path TEXT NOT NULL,
    size INTEGER NOT NULL,
    downloaded_at TEXT NOT NULL
);
"""

_SHA = "a" * 64
_DELIVERED_AT = "2026-05-02T12:00:00+00:00"
_UNIQ_PATH = "content/dating/ru/a.mp4"
_COPY_ID = "b" * 64
_COPY_SHA = "c" * 64


def _make_source(path: Path) -> None:
    """Create a legacy SQLite file missing content_type and language columns."""
    with sqlite3.connect(path) as connection:
        connection.executescript(_LEGACY_SCHEMA)
        connection.execute(
            """
            INSERT INTO stock_items (path, language, niche, profile_id, size, created_at,
                                     delivered_at, request_id)
            VALUES (?, ?, ?, NULL, 10, ?, ?, ?)
            """,
            ("content/general/ru/a.mp4", "ru", "general", "2026-05-01", _DELIVERED_AT, "req-1"),
        )
        connection.execute(
            """
            INSERT INTO stock_uniqueization (
                path, copy_id, source_sha256, copy_index, copy_sha256,
                engine_version, recipe_version, seed, effects, qc, created_at
            )
            VALUES (?, ?, ?, 1, ?, '0.2.0', 'recipe-1', 17, ?, ?, '2026-05-01')
            """,
            (
                _UNIQ_PATH,
                _COPY_ID,
                _SHA,
                _COPY_SHA,
                '[{"name": "grain"}]',
                '{"passed": true}',
            ),
        )
        connection.execute(
            "INSERT INTO titles (sha256, title, norm, created_at) VALUES (?, ?, ?, ?)",
            (_SHA, "Название", "название", "2026-05-01"),
        )
        connection.execute(
            """
            INSERT INTO step_settings (
                profile_id, step, mode, target, refill_at, photo_target, photo_refill_at,
                "limit", max_errors, max_idle_ticks, updated_at
            )
            VALUES (?, 'generation', 'auto', 30, 5, 10, 4, 1, 3, 6, ?)
            """,
            ("dating/profile_1", "2026-05-01"),
        )
        connection.execute(
            """
            INSERT INTO step_settings (
                profile_id, step, mode, target, refill_at, photo_target, photo_refill_at,
                "limit", max_errors, max_idle_ticks, updated_at
            )
            VALUES (?, 'uniq', 'auto', 3, 1, 0, 0, 1, 3, 6, ?)
            """,
            ("uniq/shorts_ru", "2026-05-01"),
        )
        connection.execute(
            """
            INSERT INTO step_state (
                profile_id, step, error_streak, idle_ticks, last_tick_at, last_success_at,
                last_progress_at, tripped_at, trip_reason, updated_at
            )
            VALUES (?, 'generation', 1, 2, NULL, NULL, NULL, NULL, NULL, ?)
            """,
            ("dating/profile_1", "2026-05-01"),
        )
        connection.execute(
            """
            INSERT INTO runtime_state (id, captcha_streak, zero_runs, updated_at)
            VALUES (1, 2, 3, ?)
            """,
            ("2026-05-01",),
        )
        connection.execute(
            "INSERT INTO alert_cooldowns (kind, sent_at) VALUES (?, ?)",
            ("supplier_crash", "2026-05-01"),
        )
        connection.execute(
            """
            INSERT INTO videos (video_id, url, author, query, status, discovered_at, updated_at)
            VALUES (?, ?, ?, ?, 'downloaded', ?, ?)
            """,
            ("video-1", "https://example.test/video", "alice", "q", "2026-05-01", "2026-05-01"),
        )
        connection.execute(
            """
            INSERT INTO downloads (video_id, sha256, path, size, downloaded_at)
            VALUES (?, ?, ?, 10, ?)
            """,
            ("video-1", _SHA, "content/ru/a.mp4", "2026-05-01"),
        )


def _assert_uniqueization_row(db_path: Path) -> None:
    connection = connect(db_path)
    try:
        row = connection.execute(
            """
            SELECT copy_id, source_sha256, copy_index, copy_sha256, engine_version,
                   recipe_version, seed, effects, qc, created_at
            FROM stock_uniqueization WHERE path = ?
            """,
            (_UNIQ_PATH,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    assert (
        row["copy_id"],
        row["source_sha256"],
        row["copy_index"],
        row["copy_sha256"],
        row["engine_version"],
        row["recipe_version"],
        row["seed"],
        row["effects"],
        row["qc"],
        row["created_at"],
    ) == (
        _COPY_ID,
        _SHA,
        1,
        _COPY_SHA,
        "0.2.0",
        "recipe-1",
        17,
        '[{"name": "grain"}]',
        '{"passed": true}',
        "2026-05-01",
    )


def _assert_target_rows(db_path: Path) -> None:
    connection = connect(db_path)
    try:
        stock = connection.execute(
            "SELECT content_type, delivered_at, request_id FROM stock_items WHERE path = ?",
            ("content/general/ru/a.mp4",),
        ).fetchone()
        assert stock is not None
        assert (stock["content_type"], stock["delivered_at"], stock["request_id"]) == (
            "video",
            _DELIVERED_AT,
            "req-1",
        )
        video = connection.execute(
            "SELECT language, status FROM videos WHERE video_id = ?", ("video-1",)
        ).fetchone()
        assert video is not None
        assert (video["language"], video["status"]) == ("", "downloaded")
        assert connection.execute("SELECT COUNT(*) FROM downloads").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM titles").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM step_settings").fetchone()[0] == 2
        uniq = connection.execute(
            "SELECT mode, target, refill_at FROM step_settings WHERE step = 'uniq'"
        ).fetchone()
        assert uniq is not None
        assert (uniq["mode"], uniq["target"], uniq["refill_at"]) == ("manual", 0, 0)
        assert connection.execute("SELECT COUNT(*) FROM step_state").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM runtime_state").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM alert_cooldowns").fetchone()[0] == 1
    finally:
        connection.close()
    _assert_uniqueization_row(db_path)


def test_import_between_sqlite_files_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path / "target"))
    source = tmp_path / "source.sqlite3"
    _make_source(source)

    counts = import_sqlite(source)
    assert counts == {
        "stock_items": 1,
        "stock_uniqueization": 1,
        "content_manifest": 0,
        "delivery_manifest": 0,
        "titles": 1,
        "step_settings": 2,
        "step_state": 1,
        "runtime_state": 1,
        "alert_cooldowns": 1,
        "videos": 1,
        "downloads": 1,
    }
    target = tmp_path / "target" / "db" / "db.sqlite3"
    _assert_target_rows(target)

    assert import_sqlite(source) == dict.fromkeys(counts, 0)
    _assert_target_rows(target)


def test_reimport_keeps_a_configured_uniq_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repeated import does not reset the uniq mode or target of the receiver."""
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path / "target"))
    source = tmp_path / "source.sqlite3"
    _make_source(source)
    import_sqlite(source)
    target = tmp_path / "target" / "db" / "db.sqlite3"
    connection = connect(target)
    try:
        connection.execute(
            """
            UPDATE step_settings
            SET mode = 'auto', target = 3, refill_at = 1
            WHERE profile_id = ? AND step = 'uniq'
            """,
            ("uniq/shorts_ru",),
        )
        connection.commit()
    finally:
        connection.close()

    assert import_sqlite(source)["step_settings"] == 0

    connection = connect(target)
    try:
        uniq = connection.execute(
            "SELECT mode, target, refill_at FROM step_settings WHERE step = 'uniq'"
        ).fetchone()
    finally:
        connection.close()
    assert uniq is not None
    assert (uniq["mode"], uniq["target"], uniq["refill_at"]) == ("auto", 3, 1)


def test_import_preserves_delivered_at_into_postgres(pg: Path, tmp_path: Path) -> None:
    source = tmp_path / "source.sqlite3"
    _make_source(source)

    counts = import_sqlite(source)

    assert counts == {
        "stock_items": 1,
        "stock_uniqueization": 1,
        "content_manifest": 0,
        "delivery_manifest": 0,
        "titles": 1,
        "step_settings": 2,
        "step_state": 1,
        "runtime_state": 1,
        "alert_cooldowns": 1,
        "videos": 1,
        "downloads": 1,
    }
    assert db_exists(pg) is True
    _assert_target_rows(pg)
    assert import_sqlite(source) == dict.fromkeys(counts, 0)
    _assert_target_rows(pg)


def test_import_preserves_uniqueization_metadata_into_postgres(
    pg: Path,
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.sqlite3"
    _make_source(source)

    counts = import_sqlite(source)

    assert counts["stock_uniqueization"] == 1
    assert db_exists(pg) is True
    _assert_uniqueization_row(pg)
    assert import_sqlite(source)["stock_uniqueization"] == 0
    _assert_uniqueization_row(pg)


def test_import_copies_delivery_snapshots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path / "target"))
    source = tmp_path / "source.sqlite3"
    _make_source(source)
    migration = import_module("content_factory.db.migrations.0024_delivery_manifest")
    connection = connect(source)
    try:
        migration.apply(connection)
        connection.execute(
            """
            INSERT INTO delivery_manifest (
                request_id, content_id, entry, path, asset_sha256, language,
                content_type, profile_id, title, hashtags, text, uniqueization,
                delivered_at, expires_at
            )
            VALUES (?, ?, 1, ?, ?, 'ru', 'video', NULL, NULL, '["#dating"]',
                    NULL, NULL, ?, ?)
            """,
            (
                "req-1",
                _SHA,
                "content/general/ru/a.mp4",
                _SHA,
                _DELIVERED_AT,
                "2026-10-29T12:00:00+00:00",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    counts = import_sqlite(source)

    assert counts["delivery_manifest"] == 1
    target = connect(tmp_path / "target" / "db" / "db.sqlite3")
    try:
        row = target.execute(
            "SELECT content_id, hashtags, delivered_at FROM delivery_manifest"
        ).fetchone()
    finally:
        target.close()
    assert row is not None
    assert (row["content_id"], row["hashtags"], row["delivered_at"]) == (
        _SHA,
        '["#dating"]',
        _DELIVERED_AT,
    )
    assert import_sqlite(source)["delivery_manifest"] == 0


def test_cli_reports_a_missing_source(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--sqlite", str(tmp_path / "missing.sqlite3")]) == 1
    assert "импорт не выполнен" in capsys.readouterr().err


def test_cli_reports_an_empty_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path / "target"))
    source = tmp_path / "empty.sqlite3"
    sqlite3.connect(source).close()

    assert main(["--sqlite", str(source)]) == 1

    assert "нет таблиц" in capsys.readouterr().err
    assert not (tmp_path / "target" / "db" / "db.sqlite3").exists()


def test_import_rejects_the_default_database_before_migrating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CONTENT_FACTORY_DATABASE_URL", raising=False)
    db_path = tmp_path / "db" / "db.sqlite3"
    db_path.parent.mkdir(parents=True)
    _make_source(db_path)

    assert main(["--sqlite", str(db_path)]) == 1
    assert "тот же файл" in capsys.readouterr().err

    with sqlite3.connect(db_path) as connection:
        tables = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert "schema_migrations" not in tables


def test_import_reads_more_than_one_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path / "target"))
    source = tmp_path / "source.sqlite3"
    _make_source(source)
    total = _BATCH_SIZE + 8
    with sqlite3.connect(source) as connection:
        connection.executemany(
            "INSERT INTO titles (sha256, title, norm, created_at) VALUES (?, ?, ?, ?)",
            [
                (f"{index:064x}", f"Заголовок {index}", f"норма {index}", "2026-05-01")
                for index in range(total - 1)
            ],
        )

    counts = import_sqlite(source)

    assert counts["titles"] == total
    connection = connect(tmp_path / "target" / "db" / "db.sqlite3")
    try:
        assert connection.execute("SELECT COUNT(*) FROM titles").fetchone()[0] == total
    finally:
        connection.close()


def test_cli_failure_hides_the_destination_password(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path / "target"))
    monkeypatch.setenv(
        "CONTENT_FACTORY_DATABASE_URL",
        "postgresql://user:topsecret@127.0.0.1:1/content_factory",
    )
    source = tmp_path / "source.sqlite3"
    _make_source(source)

    assert main(["--sqlite", str(source)]) == 1

    error = capsys.readouterr().err
    assert "topsecret" not in error
    assert "host=127.0.0.1:1" in error
    assert "dbname=content_factory" in error
