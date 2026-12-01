"""Supplier session gate against SQLite and PostgreSQL."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from content_factory.config.settings import get_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.supplier_gate import claim_session, finish_session, read_session
from content_factory.schemas.database.port import Connection

_NOW = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(params=["sqlite", "postgres"])
def connection(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Iterator[Connection]:
    """Open the same tests against SQLite and, when configured, PostgreSQL."""
    if request.param == "postgres":
        db_path = request.getfixturevalue("pg")
    else:
        monkeypatch.delenv("CONTENT_FACTORY_DATABASE_URL", raising=False)
        get_settings.cache_clear()
        db_path = tmp_path / DB_DIR / DB_FILENAME
    store = connect(db_path)
    try:
        yield store
    finally:
        store.close()


def _db_path(tmp_path: Path) -> Path:
    return tmp_path / DB_DIR / DB_FILENAME


def test_migration_creates_the_gate_table(connection: Connection) -> None:
    assert connection.has_table("supplier_sessions") is True
    assert connection.columns("supplier_sessions") == {
        "profile_id",
        "next_session_at",
        "claimed_at",
        "updated_at",
    }


def test_first_claim_opens_and_writes_the_next_session(connection: Connection) -> None:
    assert (
        claim_session(
            connection,
            "profile",
            now=_NOW,
            interval=3600.0,
            stale_after=600.0,
        )
        is True
    )

    session = read_session(connection, "profile")

    assert session is not None
    assert session.claimed_at == _NOW
    assert session.next_session_at == _NOW + timedelta(hours=1)


def test_second_claim_is_closed_until_the_next_session(connection: Connection) -> None:
    assert claim_session(connection, "profile", now=_NOW, interval=3600.0, stale_after=600.0)

    assert not claim_session(
        connection,
        "profile",
        now=_NOW + timedelta(minutes=30),
        interval=3600.0,
        stale_after=600.0,
    )
    assert claim_session(
        connection,
        "profile",
        now=_NOW + timedelta(hours=1),
        interval=3600.0,
        stale_after=600.0,
    )


def test_finish_clears_the_claim_and_writes_the_final_pause(connection: Connection) -> None:
    assert claim_session(connection, "profile", now=_NOW, interval=60.0, stale_after=600.0)
    later = _NOW + timedelta(hours=2)

    finish_session(connection, "profile", now=_NOW, next_session_at=later)

    session = read_session(connection, "profile")

    assert session is not None
    assert session.claimed_at is None
    assert session.next_session_at == later


def test_hung_claim_is_taken_over_only_after_stale_after(connection: Connection) -> None:
    assert claim_session(connection, "profile", now=_NOW, interval=0.0, stale_after=600.0)

    assert not claim_session(
        connection,
        "profile",
        now=_NOW + timedelta(minutes=5),
        interval=0.0,
        stale_after=600.0,
    )
    assert claim_session(
        connection,
        "profile",
        now=_NOW + timedelta(minutes=11),
        interval=0.0,
        stale_after=600.0,
    )


def test_unknown_profile_has_no_session(connection: Connection) -> None:
    assert read_session(connection, "missing") is None


def test_two_parallel_claims_let_exactly_one_through(
    connection: Connection,
    tmp_path: Path,
) -> None:
    barrier = Barrier(2)

    def claim() -> bool:
        store = connect(_db_path(tmp_path))
        try:
            barrier.wait(timeout=10)
            return claim_session(
                store,
                "profile",
                now=_NOW,
                interval=3600.0,
                stale_after=600.0,
            )
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: claim(), range(2)))

    assert sorted(results) == [False, True]
    assert read_session(connection, "profile") is not None
