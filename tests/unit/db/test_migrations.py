"""Transactions and cleanup of the migration runner."""

from __future__ import annotations

import importlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from content_factory.config.settings import get_settings
from content_factory.db import connection as connection_module
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError, IntegrityError
from content_factory.db.migrations import runner
from content_factory.db.migrations.runner import applied_versions


class _EmptyCursor:
    """Cursor of a statement that returns no rows."""

    rowcount = 0

    def fetchone(self) -> None:
        return None

    def fetchall(self) -> list[object]:
        return []


class _FakePostgres:
    """Record the migration calls without a PostgreSQL server."""

    dialect = "postgres"

    def __init__(self, unlock_error: DatabaseError | None = None) -> None:
        self.events: list[str] = []
        self._unlock_error = unlock_error

    def execute(self, sql: str, params: object = ()) -> _EmptyCursor:
        if "pg_advisory_unlock" in sql:
            self.events.append("unlock")
            if self._unlock_error is not None:
                raise self._unlock_error
        elif "pg_advisory_lock" in sql:
            self.events.append("lock")
        return _EmptyCursor()

    def commit(self) -> None:
        self.events.append("commit")

    def rollback(self) -> None:
        self.events.append("rollback")

    def close(self) -> None:
        self.events.append("close")


def test_failed_migration_rolls_back_its_ddl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    connection = connect(db_path)
    try:

        def apply(broken: object) -> None:
            connection.execute("CREATE TABLE broken_probe (id INTEGER)")
            raise RuntimeError("boom")

        broken = SimpleNamespace(VERSION="9999", apply=apply)
        monkeypatch.setattr(runner, "_migrations", lambda: (broken,))

        with pytest.raises(RuntimeError, match="boom"):
            runner.apply_migrations(connection, db_path=db_path)

        assert connection.has_table("broken_probe") is False
        assert "9999" not in runner.applied_versions(connection)
    finally:
        connection.close()


def test_unlock_error_does_not_replace_the_original_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _FakePostgres(unlock_error=DatabaseError("unlock failed"))

    def fail(_connection: object) -> None:
        raise RuntimeError("original")

    monkeypatch.setattr(runner, "_apply_pending", fail)

    with pytest.raises(RuntimeError, match="original"):
        runner.apply_migrations(connection, db_path=Path("/unused/db.sqlite3"))

    assert connection.events.index("rollback") < connection.events.index("unlock")


def test_connect_closes_the_connection_when_migrations_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakePostgres()
    monkeypatch.setenv(
        "CONTENT_FACTORY_DATABASE_URL",
        "postgresql://user:topsecret@db.example/content_factory",
    )
    get_settings.cache_clear()
    monkeypatch.setattr(
        connection_module._PostgresConnection,
        "open",
        classmethod(lambda cls, dsn, readonly=False: fake),
    )

    def fail(_connection: object) -> None:
        raise RuntimeError("original")

    monkeypatch.setattr(runner, "_apply_pending", fail)

    with pytest.raises(RuntimeError, match="original"):
        connection_module.connect(Path("/unused/db.sqlite3"))

    assert fake.events[-1] == "close"
    assert "unlock" in fake.events


def test_generator_servers_migration_is_idempotent_and_keeps_contract_unique(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    connection = connect(db_path)
    try:
        assert connection.has_table("generator_servers")
        assert "0005" in applied_versions(connection)
        assert connection.columns("generator_servers") == {
            "id",
            "run_id",
            "profile",
            "status",
            "contract_id",
            "ip",
            "port",
            "gpu",
            "image",
            "cost_per_hour",
            "created_at",
            "updated_at",
            "destroyed_at",
            "last_error",
        }

        migration = importlib.import_module("content_factory.db.migrations.0005_generator_servers")
        migration.apply(connection)
        migration.apply(connection)

        insert = (
            "INSERT INTO generator_servers (id, status, created_at, updated_at, contract_id) "
            "VALUES (?, ?, ?, ?, ?)"
        )
        connection.execute(insert, ("s1", "renting", "t0", "t0", None))
        connection.execute(insert, ("s2", "renting", "t0", "t0", None))
        connection.execute(insert, ("s3", "ready", "t0", "t0", "c1"))
        with pytest.raises(IntegrityError):
            connection.execute(insert, ("s4", "ready", "t0", "t0", "c1"))
    finally:
        connection.close()


class _RecordingPostgres:
    """Record the statements of a PostgreSQL-only migration."""

    dialect = "postgres"

    def __init__(self) -> None:
        self.sql: list[str] = []

    def execute(self, sql: str, params: object = ()) -> _EmptyCursor:
        self.sql.append(sql)
        return _EmptyCursor()


class _StrictSqlite:
    """Reject every statement: SQLite must keep its 64-bit seed as is."""

    dialect = "sqlite"

    def execute(self, sql: str, params: object = ()) -> _EmptyCursor:
        raise AssertionError(f"unexpected statement: {sql}")


def test_seed_column_is_widened_on_postgres_only() -> None:
    migration = importlib.import_module("content_factory.db.migrations.0007_generator_seed_bigint")

    postgres = _RecordingPostgres()
    migration.apply(postgres)

    assert len(postgres.sql) == 1
    assert "ALTER TABLE generator_items" in postgres.sql[0]
    assert "TYPE BIGINT" in postgres.sql[0]

    migration.apply(_StrictSqlite())


def test_supplier_runtime_migration_keeps_legacy_videos(tmp_path: Path) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    connection = connect(db_path)
    try:
        for table in ("supplier_cycles", "supplier_cycle_queries", "flow_runs", "flow_state"):
            assert connection.has_table(table)
        assert {"cycle_id", "lease_until", "lease_owner"} <= connection.columns("videos")

        connection.execute(
            "INSERT INTO videos (video_id, url, author, status, discovered_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("legacy", "https://example.test/legacy", "alice", "found", "t0", "t0"),
        )
        connection.commit()

        migration = importlib.import_module("content_factory.db.migrations.0012_supplier_runtime")
        migration.apply(connection)
        migration.apply(connection)
        connection.commit()

        row = connection.execute(
            "SELECT cycle_id, lease_until, lease_owner FROM videos WHERE video_id = ?",
            ("legacy",),
        ).fetchone()
        assert row is not None
        assert (row[0], row[1], row[2]) == (None, None, None)

        connection.executemany(
            "INSERT INTO flow_runs (flow, status) VALUES (?, ?)",
            (("collect", "running"), ("collect", "running")),
        )
        ids = [
            row[0] for row in connection.execute("SELECT id FROM flow_runs ORDER BY id").fetchall()
        ]
        assert ids == [1, 2]

        connection.execute(
            "INSERT INTO supplier_cycle_queries (cycle_id, language, query) VALUES (?, ?, ?)",
            (1, "ru", "q"),
        )
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO supplier_cycle_queries (cycle_id, language, query) VALUES (?, ?, ?)",
                (1, "ru", "q"),
            )
    finally:
        connection.close()


def test_supplier_runtime_migration_skips_a_missing_videos_table(tmp_path: Path) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    db_path.parent.mkdir(parents=True)
    legacy = sqlite3.connect(db_path)
    try:
        legacy.execute(
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        legacy.executemany(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            [(f"{version:04d}", "2026-11-24T12:00:00+00:00") for version in range(1, 12)],
        )
        legacy.commit()
    finally:
        legacy.close()

    connection = connect(db_path)
    try:
        assert connection.has_table("videos") is False
        for table in ("supplier_cycles", "supplier_cycle_queries", "flow_runs", "flow_state"):
            assert connection.has_table(table) is True
        assert "0012" in applied_versions(connection)
        assert "0013" in applied_versions(connection)
        assert "0014" in applied_versions(connection)
    finally:
        connection.close()


def test_retention_migration_adds_the_stamp_and_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    connection = connect(db_path)
    try:
        assert "last_cleanup_at" in connection.columns("runtime_state")
        migration = importlib.import_module("content_factory.db.migrations.0014_retention")
        migration.apply(connection)
        migration.apply(connection)

        indexes = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
    finally:
        connection.close()

    assert {
        "idx_videos_status_updated",
        "idx_downloads_path",
        "idx_stock_items_delivered",
        "idx_supplier_cycles_status_closed",
        "idx_flow_runs_finished",
        "idx_supplier_queries_unused",
    } <= indexes


def test_generator_texts_migration_creates_the_table_and_is_idempotent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    connection = connect(db_path)
    try:
        assert connection.has_table("generator_texts")
        assert "0015" in applied_versions(connection)
        assert connection.columns("generator_texts") == {
            "run_id",
            "profile",
            "file",
            "stock_stem",
            "text_json",
            "writer_model",
            "judge_model",
            "prompt_sha256",
            "rubric_sha256",
            "verdict_score",
            "verdict_scores",
            "verdict_reasons",
            "verdict_failed",
            "attempts",
            "created_at",
        }

        migration = importlib.import_module("content_factory.db.migrations.0015_generator_texts")
        migration.apply(connection)
        migration.apply(connection)

        indexes = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
    finally:
        connection.close()

    assert {
        "idx_generator_texts_stem",
        "idx_generator_texts_profile_created",
    } <= indexes
