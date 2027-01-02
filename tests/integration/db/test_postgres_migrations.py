"""Versioned migrations on PostgreSQL."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
from tests.device_trust_columns import TRUSTED_DEVICE_COLUMNS
from tests.integration.db.postgres_guard import (
    clear_libpq_environment,
    require_test_database,
)

from content_factory.db import connection as connection_module
from content_factory.db import raw_pool as raw_pool_db
from content_factory.db.connection import connect
from content_factory.db.migrations.runner import applied_versions, apply_migrations
from content_factory.schemas.database.port import Connection

_TABLES = (
    "downloads",
    "videos",
    "alert_cooldowns",
    "runtime_state",
    "step_settings",
    "step_state",
    "titles",
    "title_failures",
    "stock_items",
    "content_manifest",
    "delivery_manifest",
    "source_items",
    "source_cursors",
    "trusted_devices",
    "generator_servers",
    "generator_items",
    "generator_texts",
    "generator_prompts",
    "production_items",
    "production_item_journal",
    "raw_items",
    "raw_claims",
    "supplier_sessions",
    "supplier_queries",
    "supplier_cycle_queries",
    "supplier_cycles",
    "flow_runs",
    "flow_state",
    "stock_uniqueization",
    "uniq_qc",
    "profile_prompts",
    "profile_prompt_versions",
    "profile_checks",
    "profile_topics",
    "profile_text_settings",
    "profile_titles",
)


def test_migrations_apply_from_scratch_and_again(
    pg: Path,
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PGHOSTADDR", "127.0.0.2")
    clear_libpq_environment()
    require_test_database(postgres_url)
    connection = connect(pg)
    try:
        for table in (*_TABLES, "schema_migrations"):
            connection.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        connection.commit()
    finally:
        connection.close()

    connection_module._ready.clear()
    first = connect(pg)
    try:
        assert applied_versions(first) == (
            "0001",
            "0002",
            "0003",
            "0004",
            "0005",
            "0006",
            "0007",
            "0008",
            "0009",
            "0010",
            "0011",
            "0012",
            "0013",
            "0014",
            "0015",
            "0016",
            "0017",
            "0018",
            "0019",
            "0020",
            "0021",
            "0022",
            "0023",
            "0024",
            "0025",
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
    finally:
        first.close()

    connection_module._ready.clear()
    second = connect(pg)
    try:
        assert applied_versions(second) == (
            "0001",
            "0002",
            "0003",
            "0004",
            "0005",
            "0006",
            "0007",
            "0008",
            "0009",
            "0010",
            "0011",
            "0012",
            "0013",
            "0014",
            "0015",
            "0016",
            "0017",
            "0018",
            "0019",
            "0020",
            "0021",
            "0022",
            "0023",
            "0024",
            "0025",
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
    finally:
        second.close()


def test_adapter_reports_columns_and_tables(pg: Path) -> None:
    connection = connect(pg)
    try:
        assert "content_type" in connection.columns("stock_items")
        assert "asset_id" in connection.columns("stock_items")
        assert "language" in connection.columns("videos")
        assert {"cycle_id", "lease_until", "lease_owner"} <= connection.columns("videos")
        assert connection.has_table("downloads") is True
        assert connection.has_table("content_manifest") is True
        assert connection.has_table("delivery_manifest") is True
        assert connection.has_table("missing_table") is False
        assert connection.has_table("flow_runs") is True
        assert connection.has_table("supplier_cycles") is True
        assert connection.columns("trusted_devices") == TRUSTED_DEVICE_COLUMNS
    finally:
        connection.close()


def _constraint_definitions(connection: Connection, table: str) -> set[str]:
    """Return primary and unique constraint definitions of one table."""
    rows = connection.execute(
        """
        SELECT pg_get_constraintdef(c.oid) AS definition
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE t.relname = ? AND n.nspname = current_schema()
          AND c.contype IN ('p', 'u')
        """,
        (table,),
    ).fetchall()
    return {str(row["definition"]) for row in rows}


def _index_definition(connection: Connection, name: str) -> str | None:
    """Return the definition of one index in the current schema."""
    row = connection.execute(
        """
        SELECT pg_get_indexdef(i.indexrelid) AS definition
        FROM pg_index i
        JOIN pg_class ix ON ix.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = ix.relnamespace
        WHERE ix.relname = ? AND n.nspname = current_schema()
        """,
        (name,),
    ).fetchone()
    return None if row is None else str(row["definition"])


def test_asset_id_migration_keeps_keys_and_indexes(pg: Path) -> None:
    """Migration 0025 renames columns without losing keys or the unique index."""
    connection = connect(pg)
    try:
        for table in ("stock_items", "content_manifest", "delivery_manifest"):
            columns = connection.columns(table)
            assert "asset_id" in columns
            assert "content_id" not in columns

        manifest = _constraint_definitions(connection, "content_manifest")
        assert "PRIMARY KEY (asset_id)" in manifest
        assert "UNIQUE (path)" in manifest
        assert not any("content_id" in definition for definition in manifest)

        delivery = _constraint_definitions(connection, "delivery_manifest")
        assert "PRIMARY KEY (request_id, asset_id)" in delivery
        assert "UNIQUE (request_id, entry)" in delivery
        assert not any("content_id" in definition for definition in delivery)

        stock_index = _index_definition(connection, "idx_stock_items_asset_id")
        assert stock_index is not None
        assert stock_index.startswith("CREATE UNIQUE INDEX idx_stock_items_asset_id")
        assert "(asset_id)" in stock_index
        assert _index_definition(connection, "idx_stock_items_content_id") is None
        assert _index_definition(connection, "idx_delivery_manifest_expires_at") is not None
    finally:
        connection.close()


def test_rows_support_column_names_and_positions(pg: Path) -> None:
    connection = connect(pg)
    try:
        connection.execute(
            "INSERT INTO titles (sha256, title, norm, created_at) VALUES (?, ?, ?, ?)",
            ("a" * 64, "Название", "название", "2026-05-01"),
        )
        connection.commit()
        row = connection.execute("SELECT sha256, title FROM titles").fetchone()
        assert row is not None
        assert row["title"] == "Название"
        assert row[0] == "a" * 64
    finally:
        connection.close()


def test_guard_rejects_a_database_without_the_test_suffix() -> None:
    with pytest.raises(pytest.fail.Exception, match="_test"):
        require_test_database("postgresql://user@localhost/content_factory")


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u@localhost/content_factory_test?dbname=content_factory",
        "postgresql://u@localhost/content_factory_test?host=prod.example",
        "postgresql://u@localhost/content_factory_test?hostaddr=10.0.0.1",
        "postgresql://u@prod.example/content_factory_test",
        "postgresql://u@localhost/content_factory_test#?dbname=content_factory",
        "host=localhost dbname=content_factory_test",
        "postgresql://u@localhost/content_factory_test?service=production",
        "postgresql:///content_factory_test",
        "postgresql://u@/content_factory_test",
        "postgresql://:5432/content_factory_test",
    ],
)
def test_guard_rejects_retargeting_hostless_and_keyword_dsn(url: str) -> None:
    with pytest.raises(pytest.fail.Exception, match="CONTENT_FACTORY_TEST_DATABASE_URL"):
        require_test_database(url)


def test_guard_rejects_a_hostless_dsn_even_with_pghost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PGHOST", "prod.example")

    with pytest.raises(pytest.fail.Exception, match="host"):
        require_test_database("postgresql:///content_factory_test")


def test_guard_accepts_the_ci_and_local_dsns() -> None:
    clear_libpq_environment()
    require_test_database(
        "postgresql://content_factory:content_factory@localhost:5432/content_factory_test"
    )
    require_test_database("postgresql://postgres@127.0.0.1:55432/content_factory_test")
    require_test_database("postgresql://postgres@[::1]:55432/content_factory_test")


@pytest.mark.parametrize("query", ["host=localhost,,", "hostaddr=127.0.0.1,,"])
def test_guard_rejects_empty_host_components(query: str) -> None:
    with pytest.raises(pytest.fail.Exception, match="пустые компоненты"):
        require_test_database(f"postgresql://u@localhost/content_factory_test?{query}")


def test_guard_rejects_a_non_local_pghostaddr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PGHOSTADDR", "127.0.0.2")

    with pytest.raises(pytest.fail.Exception, match="PGHOSTADDR"):
        require_test_database("postgresql://u@localhost/content_factory_test")


@pytest.mark.parametrize("name", ["PGSERVICE", "PGSERVICEFILE"])
def test_guard_rejects_service_environment(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    monkeypatch.setenv(name, "production")

    with pytest.raises(pytest.fail.Exception, match=name):
        require_test_database("postgresql://u@localhost/content_factory_test")


def test_guard_rejects_a_pgport_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PGPORT", "5433")

    with pytest.raises(pytest.fail.Exception, match="PGPORT"):
        require_test_database("postgresql://u@localhost/content_factory_test")


def test_clear_environment_allows_the_ci_dsn_after_pgport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PGPORT", "5433")

    clear_libpq_environment()

    assert "PGPORT" not in os.environ
    require_test_database(
        "postgresql://content_factory:content_factory@localhost:5432/content_factory_test"
    )


def test_guard_rejects_an_empty_service_parameter() -> None:
    with pytest.raises(pytest.fail.Exception, match="service"):
        require_test_database("postgresql://u@localhost/content_factory_test?service=")


def test_clear_environment_drops_libpq_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "PGHOST",
        "PGHOSTADDR",
        "PGPORT",
        "PGSERVICE",
        "PGSERVICEFILE",
        "PGDATABASE",
    ):
        monkeypatch.setenv(name, "prod.example")

    clear_libpq_environment()

    for name in ("PGHOST", "PGHOSTADDR", "PGPORT", "PGSERVICE", "PGSERVICEFILE", "PGDATABASE"):
        assert name not in os.environ


def test_profile_registry_migration_upgrades_a_populated_database(
    pg: Path,
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A populated pre-0026 database keeps its rows and records the upgrade."""
    monkeypatch.setenv("CONTENT_FACTORY_DATABASE_URL", postgres_url)
    connection = connect(pg)
    try:
        connection.execute("DROP TABLE IF EXISTS profile_aliases CASCADE")
        connection.execute("DROP TABLE IF EXISTS profiles CASCADE")
        connection.execute("DROP TABLE IF EXISTS themes CASCADE")
        connection.execute("DROP TABLE IF EXISTS languages CASCADE")
        for table in (
            "profile_prompt_versions",
            "profile_prompts",
            "profile_checks",
            "profile_topics",
            "profile_text_settings",
            "profile_titles",
        ):
            connection.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        connection.execute(
            "DELETE FROM schema_migrations WHERE version IN (?, ?, ?, ?, ?, ?, ?, ?)",
            ("0026", "0027", "0028", "0029", "0030", "0031", "0032", "0033"),
        )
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

        applied = apply_migrations(connection, db_path=pg)

        assert applied == ("0026", "0027", "0028", "0029", "0030", "0031", "0032", "0033")
        assert applied_versions(connection)[-1] == "0040"
        assert connection.has_table("themes")
        assert connection.has_table("languages")
        assert connection.has_table("profiles")
        assert connection.has_table("profile_aliases")
        assert connection.has_table("profile_prompts")
        assert connection.has_table("profile_titles")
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
        connection.close()


def test_concurrent_raw_claim_assigns_unique_claim_index(pg: Path) -> None:
    """Two profiles racing for one raw item get distinct claim indexes."""
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    setup = connect(pg)
    try:
        raw_pool_db.insert_raw_item(
            setup,
            raw_id="raw-race",
            supplier_id="sup-1",
            variant_id="source",
            content_type="video",
            path="raw/sup-1/source/raw-race.mp4",
            now=now,
        )
        setup.commit()
    finally:
        setup.close()
    barrier = threading.Barrier(2)

    def claim(profile: str) -> int | None:
        connection = connect(pg)
        try:
            barrier.wait(timeout=10)
            binding = raw_pool_db.claim_raw_item(
                connection,
                supplier_id="sup-1",
                content_type="video",
                profile_id=profile,
                variant_id="main",
                item_key="item-1",
                now=now,
            )
            connection.commit()
            return None if binding is None else binding.claim_index
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        indexes = list(pool.map(claim, ["dating/profile_1", "dating/profile_2"]))
    assert sorted(indexes) == [1, 2]
