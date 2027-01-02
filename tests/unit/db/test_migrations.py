"""Transactions and cleanup of the migration runner."""

from __future__ import annotations

import importlib
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from content_factory.config.settings import get_settings
from content_factory.db import connection as connection_module
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError, IntegrityError
from content_factory.db.migrations import runner
from content_factory.db.migrations.runner import applied_versions
from content_factory.schemas.database.port import Connection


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
            "lease_until",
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


def test_uniq_seed_columns_are_numeric_on_postgres_only() -> None:
    migration = importlib.import_module("content_factory.db.migrations.0022_seed_uint64")

    postgres = _RecordingPostgres()
    migration.apply(postgres)

    assert len(postgres.sql) == 2
    assert "ALTER TABLE generator_items" in postgres.sql[0]
    assert "ALTER TABLE stock_uniqueization" in postgres.sql[1]
    assert all("TYPE NUMERIC(20,0)" in sql for sql in postgres.sql)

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


def test_generator_prompts_migration_creates_the_table_and_is_idempotent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    connection = connect(db_path)
    try:
        connection.execute("DROP TABLE IF EXISTS generator_prompts")
        migration = importlib.import_module("content_factory.db.migrations.0032_generator_prompts")

        migration.apply(connection)
        migration.apply(connection)
        connection.commit()

        assert connection.has_table("generator_prompts")
        assert set(connection.columns("generator_prompts")) == {
            "run_id",
            "profile",
            "file",
            "attempt",
            "prompt_id",
            "look_id",
            "prompt",
            "negative_prompt",
            "seed",
            "created_at",
        }
        indexes = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert {
            "idx_generator_prompts_item_prompt",
            "idx_generator_prompts_prompt_id",
        } <= indexes
        now = "2026-05-01T12:00:00+00:00"
        connection.execute(
            """
            INSERT INTO generator_prompts (
                run_id, profile, file, attempt, prompt_id, look_id, prompt,
                negative_prompt, seed, created_at
            ) VALUES ('run-1', 'dating/profile_1', 'a.mp4', 1, 'p1', 'c01',
                      'scene', NULL, 11, ?)
            """,
            (now,),
        )
        connection.execute(
            """
            INSERT INTO generator_prompts (
                run_id, profile, file, attempt, prompt_id, look_id, prompt,
                negative_prompt, seed, created_at
            ) VALUES ('run-1', 'dating/profile_1', 'a.mp4', 1, 'p1', 'c01',
                      'changed', 'negative', 22, ?)
            ON CONFLICT (run_id, profile, file, attempt) DO NOTHING
            """,
            (now,),
        )
        connection.commit()
        row = connection.execute(
            "SELECT prompt, negative_prompt, seed FROM generator_prompts"
        ).fetchone()
        assert row is not None
        assert (row["prompt"], row["negative_prompt"], int(row["seed"])) == ("scene", None, 11)
    finally:
        connection.close()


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
            "title",
            "topic_id",
            "topic_text",
            "prompt_card_id",
            "prompt_version",
            "check_results",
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


@pytest.mark.parametrize("column", ["cycle_id", "language", "query"])
def test_supplier_cycle_queries_rejects_a_null_key(
    tmp_path: Path,
    column: str,
) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    values: dict[str, object] = {"cycle_id": 1, "language": "ru", "query": "q"}
    values[column] = None
    try:
        assert "0016" in applied_versions(connection)
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO supplier_cycle_queries (cycle_id, language, query) VALUES (?, ?, ?)",
                (values["cycle_id"], values["language"], values["query"]),
            )
    finally:
        connection.close()


def test_flow_state_requires_updated_at(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO flow_state (flow) VALUES (?)",
                ("collect",),
            )
    finally:
        connection.close()


def test_not_null_migration_keeps_legacy_rows_and_rebuilds_strict_tables(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    connection = connect(db_path)
    try:
        connection.execute("DROP TABLE supplier_cycle_queries")
        connection.execute("DROP TABLE flow_state")
        connection.commit()
        legacy = importlib.import_module("content_factory.db.migrations.0012_supplier_runtime")
        legacy.apply(connection)
        indexes = importlib.import_module(
            "content_factory.db.migrations.0013_supplier_cycle_indexes"
        )
        indexes.apply(connection)
        connection.execute(
            "INSERT INTO supplier_cycle_queries (cycle_id, language, query, links) "
            "VALUES (?, ?, ?, ?)",
            (7, "ru", "q", 3),
        )
        connection.execute(
            "INSERT INTO flow_state (flow, empty_streak, updated_at) VALUES (?, ?, NULL)",
            ("collect", 2),
        )
        connection.commit()

        migration = importlib.import_module(
            "content_factory.db.migrations.0016_not_null_cycle_keys"
        )
        migration.apply(connection)
        migration.apply(connection)
        connection.commit()

        query = connection.execute(
            "SELECT cycle_id, language, query, links FROM supplier_cycle_queries"
        ).fetchone()
        assert query is not None
        assert (query[0], query[1], query[2], query[3]) == (7, "ru", "q", 3)

        state = connection.execute(
            "SELECT empty_streak, updated_at FROM flow_state WHERE flow = ?",
            ("collect",),
        ).fetchone()
        assert state is not None
        assert state[0] == 2
        assert state[1] is not None
        assert datetime.fromisoformat(str(state[1])).tzinfo is not None

        rebuilt_indexes = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
    finally:
        connection.close()

    assert "idx_supplier_cycle_queries_lookup" in rebuilt_indexes


def test_not_null_migration_refuses_null_cycle_keys(tmp_path: Path) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    connection = connect(db_path)
    try:
        connection.execute("DROP TABLE supplier_cycle_queries")
        connection.commit()
        legacy = importlib.import_module("content_factory.db.migrations.0012_supplier_runtime")
        legacy.apply(connection)
        connection.execute(
            "INSERT INTO supplier_cycle_queries (cycle_id, language, query) VALUES (NULL, ?, ?)",
            ("ru", "q"),
        )
        connection.commit()

        migration = importlib.import_module(
            "content_factory.db.migrations.0016_not_null_cycle_keys"
        )
        with pytest.raises(DatabaseError, match="NULL в ключе"):
            migration.apply(connection)
    finally:
        connection.close()


def test_generator_run_kind_migration_skips_a_missing_journal_table(tmp_path: Path) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    db_path.parent.mkdir(parents=True)
    legacy = sqlite3.connect(db_path)
    try:
        legacy.execute(
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        legacy.executemany(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            [(f"{version:04d}", "2026-11-24T12:00:00+00:00") for version in range(1, 19)],
        )
        legacy.commit()
    finally:
        legacy.close()

    connection = connect(db_path)
    try:
        assert connection.has_table("generator_runs") is False
        assert "0019" in applied_versions(connection)
    finally:
        connection.close()


def test_generator_run_kind_migration_adds_the_column_once(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        migration = importlib.import_module("content_factory.db.migrations.0019_generator_run_kind")
        assert "run_kind" in connection.columns("generator_runs")
        migration.apply(connection)
        assert "run_kind" in connection.columns("generator_runs")
    finally:
        connection.close()


def test_uniq_target_migration_skips_a_missing_settings_table(tmp_path: Path) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    db_path.parent.mkdir(parents=True)
    legacy = sqlite3.connect(db_path)
    try:
        legacy.execute(
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        legacy.executemany(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            [(f"{version:04d}", "2026-11-24T12:00:00+00:00") for version in range(1, 20)],
        )
        legacy.commit()
    finally:
        legacy.close()

    connection = connect(db_path)
    try:
        assert connection.has_table("step_settings") is False
        assert "0020" in applied_versions(connection)
    finally:
        connection.close()


def test_uniq_qc_migration_creates_the_queue_table_and_index(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        assert connection.has_table("uniq_qc") is True
        assert connection.columns("uniq_qc") == {
            "profile_id",
            "source_path",
            "copy_index",
            "status",
            "owner",
            "lease_until",
            "attempt",
            "result_sha256",
            "output_sha256",
            "reason",
            "checked_at",
            "created_at",
            "updated_at",
            "content_id_status",
            "content_id_reason",
            "similarity_original",
            "similarity_max_sibling",
            "check_reason",
            "check_results",
        }
        indexes = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'uniq_qc'"
            ).fetchall()
        }
        assert "idx_uniq_qc_queue" in indexes
        assert "0021" in applied_versions(connection)
    finally:
        connection.close()


def test_uniq_target_migration_resets_every_old_uniq_row(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        connection.execute(
            """
            INSERT INTO step_settings (
                profile_id, step, mode, target, refill_at, "limit", max_errors,
                max_idle_ticks, updated_at
            )
            VALUES ('uniq/shorts_ru', 'uniq', 'auto', 3, 1, 1, 3, 6, '2026-11-24')
            """
        )
        migration = importlib.import_module("content_factory.db.migrations.0020_uniq_target")
        migration.apply(connection)
        row = connection.execute(
            "SELECT mode, target, refill_at FROM step_settings WHERE step = 'uniq'"
        ).fetchone()
        assert row is not None
        assert tuple(row) == ("manual", 0, 0)
    finally:
        connection.close()


def test_content_manifest_migration_creates_the_table_and_indexes(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        assert "0023" in applied_versions(connection)
        assert connection.has_table("content_manifest") is True
        assert connection.columns("content_manifest") == {
            "asset_id",
            "path",
            "asset_sha256",
            "profile_id",
            "profile_type",
            "method",
            "theme",
            "language",
            "content_type",
            "origin",
            "created_at",
            "expires_at",
            "data",
        }
        assert "asset_id" in connection.columns("stock_items")
        indexes = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
    finally:
        connection.close()

    assert {
        "idx_stock_items_asset_id",
        "idx_content_manifest_asset_sha256",
        "idx_content_manifest_profile_id",
        "idx_content_manifest_created_at",
        "idx_content_manifest_expires_at",
    } <= indexes


def test_delivery_manifest_migration_creates_the_table_and_index(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        assert "0024" in applied_versions(connection)
        assert connection.has_table("delivery_manifest") is True
        assert connection.columns("delivery_manifest") == {
            "request_id",
            "asset_id",
            "entry",
            "path",
            "asset_sha256",
            "language",
            "content_type",
            "profile_id",
            "title",
            "hashtags",
            "text",
            "uniqueization",
            "delivered_at",
            "expires_at",
        }
        indexes = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
    finally:
        connection.close()

    assert "idx_delivery_manifest_expires_at" in indexes


def _downgrade_to_0024(connection: Connection) -> None:
    """Rename the identity columns back to the pre-0025 ``content_id``."""
    connection.execute("DROP INDEX IF EXISTS idx_stock_items_asset_id")
    connection.execute("ALTER TABLE stock_items RENAME COLUMN asset_id TO content_id")
    connection.execute("CREATE UNIQUE INDEX idx_stock_items_content_id ON stock_items(content_id)")
    connection.execute("ALTER TABLE content_manifest RENAME COLUMN asset_id TO content_id")
    connection.execute("ALTER TABLE delivery_manifest RENAME COLUMN asset_id TO content_id")


def _primary_key(connection: Connection, table: str) -> tuple[str, ...]:
    """Return the primary key columns of one SQLite table in key order."""
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    keyed = sorted((int(row["pk"]), str(row["name"])) for row in rows if int(row["pk"]) > 0)
    return tuple(name for _position, name in keyed)


def test_content_manifest_migration_backfills_legacy_stock_before_the_rename(
    tmp_path: Path,
) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        connection.execute("DROP TABLE content_manifest")
        connection.execute("DROP INDEX IF EXISTS idx_stock_items_asset_id")
        connection.execute("ALTER TABLE stock_items DROP COLUMN asset_id")
        connection.execute(
            """
            INSERT INTO stock_items (
                path, language, niche, profile_id, size, created_at, content_type
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("content/general/ru/a.mp4", "ru", "general", None, 10, "2026-05-01", "video"),
        )
        manifest_migration = importlib.import_module(
            "content_factory.db.migrations.0023_content_manifest"
        )
        manifest_migration.apply(connection)

        stock = connection.execute(
            "SELECT content_id FROM stock_items WHERE path = ?",
            ("content/general/ru/a.mp4",),
        ).fetchone()
        manifest = connection.execute(
            """
            SELECT content_id, asset_sha256, profile_id, theme, language, content_type,
                   origin, created_at, expires_at, data
            FROM content_manifest WHERE path = ?
            """,
            ("content/general/ru/a.mp4",),
        ).fetchone()
        assert stock is not None and manifest is not None
        content_id = str(stock["content_id"])
        assert str(manifest["content_id"]) == content_id
        assert UUID(content_id).version == 4
        assert manifest["asset_sha256"] == ""
        assert manifest["profile_id"] is None
        assert (manifest["theme"], manifest["language"], manifest["content_type"]) == (
            "general",
            "ru",
            "video",
        )
        assert manifest["origin"] == "legacy"
        assert manifest["data"] == '{"legacy":true}'
        created = datetime.fromisoformat(str(manifest["created_at"]))
        expires = datetime.fromisoformat(str(manifest["expires_at"]))
        assert expires - created == timedelta(days=180)

        asset_migration = importlib.import_module("content_factory.db.migrations.0025_asset_id")
        asset_migration.apply(connection)

        renamed_stock = connection.execute("SELECT asset_id FROM stock_items").fetchone()
        renamed_manifest = connection.execute("SELECT asset_id FROM content_manifest").fetchone()
        assert renamed_stock is not None and renamed_manifest is not None
        assert (renamed_stock["asset_id"], renamed_manifest["asset_id"]) == (
            content_id,
            content_id,
        )
        assert "content_id" not in connection.columns("stock_items")
        assert "content_id" not in connection.columns("content_manifest")

        asset_migration.apply(connection)

        assert connection.execute("SELECT COUNT(*) FROM content_manifest").fetchone()[0] == 1
    finally:
        connection.close()


def test_asset_id_migration_keeps_rows_keys_and_indexes(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        _downgrade_to_0024(connection)
        asset_id = "11111111-1111-4111-8111-111111111111"
        path = "content/general/ru/a.mp4"
        delivered_at = "2026-05-01T12:00:00+00:00"
        expires = "2026-10-28T12:00:00+00:00"
        connection.execute(
            """
            INSERT INTO stock_items (
                path, language, niche, profile_id, size, created_at, content_type, content_id
            )
            VALUES (?, 'ru', 'general', NULL, 10, ?, 'video', ?)
            """,
            (path, delivered_at, asset_id),
        )
        connection.execute(
            """
            INSERT INTO stock_items (
                path, language, niche, profile_id, size, created_at, content_type
            )
            VALUES ('content/general/ru/b.mp4', 'ru', 'general', NULL, 10, ?, 'video')
            """,
            (delivered_at,),
        )
        connection.execute(
            """
            INSERT INTO content_manifest (
                content_id, path, asset_sha256, theme, language, content_type,
                origin, created_at, expires_at, data
            )
            VALUES (?, ?, '', 'general', 'ru', 'video', 'legacy', ?, ?, '{"legacy":true}')
            """,
            (asset_id, path, delivered_at, expires),
        )
        connection.execute(
            """
            INSERT INTO delivery_manifest (
                request_id, content_id, entry, path, asset_sha256, language,
                content_type, profile_id, title, hashtags, text, uniqueization,
                delivered_at, expires_at
            )
            VALUES ('request-1', ?, 1, ?, '', 'ru', 'video', NULL, NULL, '[]',
                    NULL, NULL, ?, ?)
            """,
            (asset_id, path, delivered_at, expires),
        )
        connection.commit()

        migration = importlib.import_module("content_factory.db.migrations.0025_asset_id")
        migration.apply(connection)
        migration.apply(connection)

        for table in ("stock_items", "content_manifest", "delivery_manifest"):
            columns = connection.columns(table)
            assert "asset_id" in columns
            assert "content_id" not in columns
        stock = connection.execute(
            "SELECT asset_id FROM stock_items WHERE path = ?",
            (path,),
        ).fetchone()
        manifest = connection.execute(
            "SELECT asset_id FROM content_manifest WHERE path = ?",
            (path,),
        ).fetchone()
        delivery = connection.execute(
            "SELECT asset_id FROM delivery_manifest WHERE request_id = 'request-1'"
        ).fetchone()
        assert stock is not None and manifest is not None and delivery is not None
        assert (stock["asset_id"], manifest["asset_id"], delivery["asset_id"]) == (
            asset_id,
            asset_id,
            asset_id,
        )
        assert _primary_key(connection, "content_manifest") == ("asset_id",)
        assert _primary_key(connection, "delivery_manifest") == ("request_id", "asset_id")

        indexes = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert "idx_stock_items_asset_id" in indexes
        assert "idx_stock_items_content_id" not in indexes
        assert "idx_delivery_manifest_expires_at" in indexes

        with pytest.raises(IntegrityError):
            connection.execute(
                "UPDATE stock_items SET asset_id = ? WHERE path = 'content/general/ru/b.mp4'",
                (asset_id,),
            )
    finally:
        connection.close()


def test_asset_id_is_unique_across_stock_rows(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        connection.execute(
            """
            INSERT INTO stock_items (
                path, language, niche, profile_id, size, created_at, content_type
            )
            VALUES (?, ?, ?, NULL, 1, ?, 'video')
            """,
            ("content/general/ru/a.mp4", "ru", "general", "2026-05-01"),
        )
        connection.execute(
            """
            INSERT INTO stock_items (
                path, language, niche, profile_id, size, created_at, content_type
            )
            VALUES (?, ?, ?, NULL, 1, ?, 'video')
            """,
            ("content/general/ru/b.mp4", "ru", "general", "2026-05-01"),
        )
        connection.execute(
            "UPDATE stock_items SET asset_id = ? WHERE path = ?",
            ("11111111-1111-4111-8111-111111111111", "content/general/ru/a.mp4"),
        )
        with pytest.raises(IntegrityError):
            connection.execute(
                "UPDATE stock_items SET asset_id = ? WHERE path = ?",
                ("11111111-1111-4111-8111-111111111111", "content/general/ru/b.mp4"),
            )
    finally:
        connection.close()


def test_profile_registry_migration_creates_catalogs_and_indexes(tmp_path: Path) -> None:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        migration = importlib.import_module("content_factory.db.migrations.0026_profile_registry")
        migration.apply(connection)
        migration.apply(connection)

        tables = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert {"languages", "profiles", "themes"} <= tables
        assert {
            "profile_id",
            "name",
            "language",
            "theme",
            "profile_type",
            "method",
            "pipeline",
            "deliverable",
        } <= set(connection.columns("profiles"))
        indexes = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert {
            "idx_profiles_deliverable_language",
            "idx_profiles_deliverable_theme",
        } <= indexes

        now = "2026-05-01T12:00:00+00:00"
        connection.execute(
            "INSERT INTO languages (code, title, stock_target, created_at, updated_at)"
            " VALUES ('ru', 'Русский', 10, ?, ?)",
            (now, now),
        )
        connection.execute(
            "INSERT INTO themes (code, title, created_at, updated_at)"
            " VALUES ('psychology', 'Психология', ?, ?)",
            (now, now),
        )
        connection.execute(
            "INSERT INTO profiles ("
            " profile_id, name, language, theme, profile_type, method, pipeline,"
            " deliverable, created_at, updated_at"
            ") VALUES ('psychology/profile_1', 'profile_1', 'ru', 'psychology',"
            " 'shorts', 'generation', 'generation,text,assembly', 1, ?, ?)",
            (now, now),
        )
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO profiles ("
                " profile_id, name, language, theme, profile_type, method, pipeline,"
                " deliverable, created_at, updated_at"
                ") VALUES ('psychology/profile_2', 'profile_2', 'ru', 'missing',"
                " 'shorts', 'generation', 'generation,text,assembly', 1, ?, ?)",
                (now, now),
            )
    finally:
        connection.close()


def test_profile_registry_migration_upgrades_a_populated_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A populated 0025 database keeps its rows and records 0026 and 0027."""
    db_path = tmp_path / "db" / "db.sqlite3"
    before_0026 = tuple(
        name
        for name in runner.MIGRATION_MODULES
        if not name.endswith(
            (
                "0026_profile_registry",
                "0027_profile_identity",
                "0028_uniq_content_id",
                "0029_uniq_profile_checks",
                "0030_profile_text_data",
                "0031_profile_check_prompts",
                "0032_generator_prompts",
                "0033_profile_multi_channel",
                "0034_production_items",
                "0035_raw_pool",
                "0036_profile_text_bank",
                "0037_audio_rotation",
                "0038_server_lease",
                "0039_generation_rework",
                "0040_asset_provenance",
            )
        )
    )
    monkeypatch.setattr(runner, "MIGRATION_MODULES", before_0026)
    connection_module._ready.clear()
    connection = connect(db_path)
    try:
        assert applied_versions(connection)[-1] == "0025"
        assert not connection.has_table("profiles")
        now = "2026-05-01T12:00:00+00:00"
        connection.execute(
            """
            INSERT INTO stock_items (
                path, language, niche, profile_id, size, created_at, content_type
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("content/general/ru/kept.mp4", "ru", "general", None, 5, now, "video"),
        )
        connection.commit()

        monkeypatch.undo()
        applied = runner.apply_migrations(connection, db_path=db_path)

        assert applied == (
            "0026",
            "0027",
            "0028",
            "0029",
            "0030",
            "0031",
            "0032",
            "0033",
            "0034",
            "0035",
            "0036",
            "0037",
            "0038",
            "0039",
            "0040",
        )
        assert applied_versions(connection)[-1] == "0040"
        assert connection.has_table("profile_prompts")
        assert connection.has_table("themes")
        assert connection.has_table("languages")
        assert connection.has_table("profiles")
        row = connection.execute(
            "SELECT path, language, niche FROM stock_items WHERE path = ?",
            ("content/general/ru/kept.mp4",),
        ).fetchone()
        assert row is not None
        assert (row["path"], row["language"], row["niche"]) == (
            "content/general/ru/kept.mp4",
            "ru",
            "general",
        )
        total = connection.execute("SELECT COUNT(*) AS total FROM profiles").fetchone()
        assert total is not None
        assert total["total"] == 0
    finally:
        connection_module._ready.clear()
        connection.close()


def test_profile_check_prompts_migration_adds_missing_columns_and_is_idempotent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    connection = connect(db_path)
    try:
        for column in ("questions", "rubric", "criteria_prompts"):
            connection.execute(f"ALTER TABLE profile_checks DROP COLUMN {column}")
        connection.commit()
        assert not {"questions", "rubric", "criteria_prompts"} & connection.columns(
            "profile_checks"
        )

        migration = importlib.import_module(
            "content_factory.db.migrations.0031_profile_check_prompts"
        )
        migration.apply(connection)
        migration.apply(connection)
        connection.commit()

        assert {"questions", "rubric", "criteria_prompts"} <= connection.columns("profile_checks")
    finally:
        connection.close()


def test_profile_text_data_migration_creates_tables_columns_and_is_idempotent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    connection = connect(db_path)
    try:
        assert "0030" in applied_versions(connection)
        assert "0031" in applied_versions(connection)
        expected_columns = {
            "profile_prompts": {
                "id",
                "profile_id",
                "role",
                "card_id",
                "title",
                "description",
                "body",
                "position",
                "enabled",
                "created_at",
                "updated_at",
            },
            "profile_prompt_versions": {
                "id",
                "prompt_id",
                "version",
                "title",
                "description",
                "body",
                "created_at",
            },
            "profile_checks": {
                "profile_id",
                "check_id",
                "kind",
                "stage",
                "enabled",
                "position",
                "name",
                "description",
                "model",
                "reasoning_effort",
                "prompt",
                "questions",
                "rubric",
                "criteria",
                "criteria_prompts",
                "floors",
                "pass_score",
                "thresholds",
                "params",
                "artifact",
                "frames",
                "attempts",
                "timeout_seconds",
                "created_at",
                "updated_at",
            },
            "profile_topics": {
                "id",
                "profile_id",
                "text",
                "active",
                "last_used_at",
                "use_count",
                "created_at",
                "updated_at",
            },
            "profile_text_settings": {
                "profile_id",
                "writer_model",
                "writer_reasoning_effort",
                "topic_window",
                "title_window",
                "updated_at",
            },
            "profile_titles": {
                "id",
                "profile_id",
                "title",
                "title_key",
                "source",
                "run_id",
                "file",
                "created_at",
            },
        }
        for table, columns in expected_columns.items():
            assert connection.has_table(table)
            assert connection.columns(table) == columns
        assert {
            "title",
            "topic_id",
            "topic_text",
            "prompt_card_id",
            "prompt_version",
            "check_results",
        } <= connection.columns("generator_texts")

        migration = importlib.import_module("content_factory.db.migrations.0030_profile_text_data")
        migration.apply(connection)
        migration.apply(connection)
        now = "2026-12-01T10:00:00+00:00"
        connection.execute(
            "INSERT INTO profile_prompts ("
            " profile_id, role, card_id, body, created_at, updated_at"
            ") VALUES ('profile_9', 'text', 'main', 'body', ?, ?)",
            (now, now),
        )
        connection.execute(
            "INSERT INTO profile_prompt_versions ("
            " prompt_id, version, body, created_at"
            ") VALUES (1, 1, 'body', ?)",
            (now,),
        )
        connection.execute(
            "INSERT INTO profile_topics (profile_id, text, created_at, updated_at) "
            "VALUES ('profile_9', 'topic', ?, ?)",
            (now, now),
        )
        connection.execute("INSERT INTO profile_text_settings (profile_id) VALUES ('profile_9')")
        connection.execute(
            "INSERT INTO profile_titles ("
            " profile_id, title, title_key, source, created_at"
            ") VALUES ('profile_9', 'Title', 'title', 'import', ?)",
            (now,),
        )
        connection.commit()
        assert connection.execute("SELECT COUNT(*) FROM profile_prompts").fetchone()[0] == 1
        settings_row = connection.execute(
            "SELECT topic_window, title_window FROM profile_text_settings"
        ).fetchone()
        assert settings_row is not None
        assert (settings_row[0], settings_row[1]) == (50, 50)
        with pytest.raises(IntegrityError):
            connection.execute(
                "INSERT INTO profile_prompts ("
                " profile_id, role, card_id, body, created_at, updated_at"
                ") VALUES ('profile_9', 'text', 'main', 'other', ?, ?)",
                (now, now),
            )
    finally:
        connection.close()


def test_profile_multi_channel_migration_adds_column_and_keeps_existing_false(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    connection = connect(db_path)
    try:
        connection.execute("ALTER TABLE profiles DROP COLUMN multi_channel")
        connection.commit()
        assert "multi_channel" not in connection.columns("profiles")
        now = "2026-12-01T10:00:00+00:00"
        connection.execute(
            "INSERT INTO languages (code, title, stock_target, created_at, updated_at)"
            " VALUES ('ru', 'Русский', 10, ?, ?)",
            (now, now),
        )
        connection.execute(
            "INSERT INTO themes (code, title, created_at, updated_at)"
            " VALUES ('dating', 'dating', ?, ?)",
            (now, now),
        )
        connection.execute(
            "INSERT INTO profiles ("
            " profile_id, name, language, theme, profile_type, method, pipeline,"
            " deliverable, canonical_id, created_at, updated_at"
            ") VALUES ('dating/profile_1', 'profile_1', 'ru', 'dating',"
            " 'shorts', 'generation', '[\"generation\",\"assembly\"]',"
            " 1, 'profile_1', ?, ?)",
            (now, now),
        )
        connection.commit()
        migration = importlib.import_module(
            "content_factory.db.migrations.0033_profile_multi_channel"
        )

        migration.apply(connection)
        migration.apply(connection)
        connection.commit()

        assert "multi_channel" in connection.columns("profiles")
        row = connection.execute(
            "SELECT multi_channel FROM profiles WHERE profile_id = ?",
            ("dating/profile_1",),
        ).fetchone()
        assert row is not None
        assert int(row["multi_channel"]) == 0

        connection.execute(
            "UPDATE profiles SET multi_channel = 1 WHERE profile_id = ?",
            ("dating/profile_1",),
        )
        connection.commit()
        migration.apply(connection)
        connection.commit()
        row = connection.execute(
            "SELECT multi_channel FROM profiles WHERE profile_id = ?",
            ("dating/profile_1",),
        ).fetchone()
        assert row is not None
        assert int(row["multi_channel"]) == 1
    finally:
        connection.close()


def test_profile_multi_channel_migration_skips_a_missing_profiles_table(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "db" / "db.sqlite3"
    connection = connect(db_path)
    try:
        connection.execute("DROP TABLE IF EXISTS profile_aliases")
        connection.execute("DROP TABLE IF EXISTS profiles")
        connection.commit()
        migration = importlib.import_module(
            "content_factory.db.migrations.0033_profile_multi_channel"
        )

        migration.apply(connection)
        migration.apply(connection)
    finally:
        connection.close()
