"""Row leases, run journal and step pauses of the supplier runtime."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from content_factory.db.connection import connect
from content_factory.db.supplier_flow_state import (
    mark_success,
    pause_flow,
    read_flow_state,
    resume_flow,
)
from content_factory.db.supplier_lease import claim_batch, release_batch
from content_factory.db.supplier_runs import (
    DONE,
    EMPTY,
    FAILED,
    RUNNING,
    finish_run,
    last_started_at,
    last_success_at,
    start_run,
)
from content_factory.schemas.database.port import Connection

_NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
_LATER = _NOW + timedelta(hours=1)
_FLOW = "collect"


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[Connection]:
    connection = connect(tmp_path / "db" / "db.sqlite3")
    yield connection
    connection.close()


def _add_video(
    connection: Connection,
    video_id: str,
    *,
    status: str = "found",
    discovered_at: datetime = _NOW,
    language: str = "ru",
) -> None:
    connection.execute(
        """
        INSERT INTO videos (video_id, url, author, language, status, discovered_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            video_id,
            f"https://example.test/{video_id}",
            "alice",
            language,
            status,
            discovered_at.isoformat(),
            discovered_at.isoformat(),
        ),
    )
    connection.commit()


def _lease(connection: Connection, video_id: str) -> tuple[str, str | None, str | None]:
    row = connection.execute(
        "SELECT status, lease_owner, lease_until FROM videos WHERE video_id = ?",
        (video_id,),
    ).fetchone()
    assert row is not None
    return str(row["status"]), row["lease_owner"], row["lease_until"]


def test_claim_returns_queued_rows_without_changing_status(connection: Connection) -> None:
    for video_id in ("v1", "v2", "v3"):
        _add_video(connection, video_id)
    _add_video(connection, "downloaded", status="downloaded")

    claimed = claim_batch(
        connection,
        status="found",
        limit=2,
        owner="tick-a",
        now=_NOW,
        ttl=60,
    )

    assert len(claimed) == 2
    assert {item.video_id for item in claimed} <= {"v1", "v2", "v3"}
    assert {item.lease_owner for item in claimed} == {"tick-a"}
    assert {item.lease_until for item in claimed} == {_NOW + timedelta(seconds=60)}
    for item in claimed:
        status, owner, lease_until = _lease(connection, item.video_id)
        assert status == "found"
        assert owner == "tick-a"
        assert lease_until == (_NOW + timedelta(seconds=60)).isoformat()


def test_claim_can_limit_rows_to_languages_with_a_deficit(
    connection: Connection,
) -> None:
    _add_video(connection, "ru-1", language="ru")
    _add_video(connection, "en-1", language="en")

    claimed = claim_batch(
        connection,
        status="found",
        limit=5,
        owner="tick-a",
        now=_NOW,
        ttl=60,
        languages=("en",),
    )

    assert [item.video_id for item in claimed] == ["en-1"]
    assert _lease(connection, "ru-1")[1:] == (None, None)
    assert _lease(connection, "en-1")[1] == "tick-a"


def test_claim_with_no_deficit_language_takes_nothing(connection: Connection) -> None:
    _add_video(connection, "ru-1", language="ru")

    claimed = claim_batch(
        connection,
        status="found",
        limit=5,
        owner="tick-a",
        now=_NOW,
        ttl=60,
        languages=(),
    )

    assert claimed == ()
    assert _lease(connection, "ru-1")[1:] == (None, None)


def test_two_sequential_claims_do_not_share_a_row(connection: Connection) -> None:
    _add_video(connection, "v1")
    _add_video(connection, "v2")

    first = claim_batch(connection, status="found", limit=1, owner="tick-a", now=_NOW, ttl=60)
    second = claim_batch(connection, status="found", limit=1, owner="tick-b", now=_NOW, ttl=60)

    assert len(first) == 1
    assert len(second) == 1
    assert first[0].video_id != second[0].video_id


@pytest.mark.parametrize("ttl", [0, -60])
def test_expired_lease_is_claimed_again(connection: Connection, ttl: float) -> None:
    _add_video(connection, "v1")

    first = claim_batch(connection, status="found", limit=1, owner="tick-a", now=_NOW, ttl=ttl)
    second = claim_batch(connection, status="found", limit=1, owner="tick-b", now=_NOW, ttl=60)

    assert [item.video_id for item in first] == ["v1"]
    assert [item.video_id for item in second] == ["v1"]
    assert _lease(connection, "v1")[1] == "tick-b"


def test_lease_is_reclaimed_after_its_ttl(connection: Connection) -> None:
    _add_video(connection, "v1")
    claim_batch(connection, status="found", limit=1, owner="tick-a", now=_NOW, ttl=60)

    claimed = claim_batch(
        connection,
        status="found",
        limit=1,
        owner="tick-b",
        now=_NOW + timedelta(seconds=61),
        ttl=60,
    )

    assert [item.video_id for item in claimed] == ["v1"]


def test_release_clears_only_the_owner_rows(connection: Connection) -> None:
    _add_video(connection, "v1")
    _add_video(connection, "v2")
    claim_batch(connection, status="found", limit=1, owner="tick-a", now=_NOW, ttl=60)
    claim_batch(connection, status="found", limit=1, owner="tick-b", now=_NOW, ttl=60)

    released = release_batch(connection, ("v1", "v2"), owner="tick-a")

    assert released == 1
    assert _lease(connection, "v1") == ("found", None, None)
    assert _lease(connection, "v2") == (
        "found",
        "tick-b",
        (_NOW + timedelta(seconds=60)).isoformat(),
    )


def test_release_of_unknown_ids_does_nothing(connection: Connection) -> None:
    assert release_batch(connection, ("missing",), owner="tick-a") == 0


def test_empty_queue_returns_no_rows(connection: Connection) -> None:
    assert claim_batch(connection, status="found", limit=5, owner="tick-a", now=_NOW, ttl=60) == ()


@pytest.mark.parametrize("limit", [0, -1])
def test_non_positive_limit_claims_nothing(connection: Connection, limit: int) -> None:
    _add_video(connection, "v1")

    assert (
        claim_batch(connection, status="found", limit=limit, owner="tick-a", now=_NOW, ttl=60) == ()
    )
    assert _lease(connection, "v1") == ("found", None, None)


def test_legacy_rows_without_lease_columns_are_claimable(connection: Connection) -> None:
    connection.execute(
        """
        INSERT INTO videos (
            video_id, url, author, status, discovered_at, updated_at,
            cycle_id, lease_until, lease_owner
        ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL)
        """,
        (
            "legacy",
            "https://example.test/legacy",
            "alice",
            "found",
            _NOW.isoformat(),
            _NOW.isoformat(),
        ),
    )
    connection.commit()

    claimed = claim_batch(connection, status="found", limit=1, owner="tick-a", now=_NOW, ttl=60)

    assert [item.video_id for item in claimed] == ["legacy"]


def test_start_run_writes_a_running_row(connection: Connection) -> None:
    run_id = start_run(connection, _FLOW, now=_NOW)

    row = connection.execute(
        "SELECT flow, started_at, finished_at, taken, produced, skipped, status, error "
        "FROM flow_runs WHERE id = ?",
        (run_id,),
    ).fetchone()
    assert row is not None
    assert row["flow"] == _FLOW
    assert row["started_at"] == _NOW.isoformat()
    assert row["finished_at"] is None
    assert (row["taken"], row["produced"], row["skipped"]) == (0, 0, 0)
    assert row["status"] == RUNNING
    assert row["error"] is None


def test_repeated_start_run_creates_a_new_row(connection: Connection) -> None:
    first = start_run(connection, _FLOW, now=_NOW)
    second = start_run(connection, _FLOW, now=_NOW)

    assert first != second
    count = connection.execute("SELECT COUNT(*) FROM flow_runs").fetchone()
    assert count is not None
    assert count[0] == 2


def test_finish_run_writes_counters_and_status(connection: Connection) -> None:
    run_id = start_run(connection, _FLOW, now=_NOW)

    finish_run(
        connection,
        run_id,
        now=_LATER,
        status=DONE,
        taken=4,
        produced=3,
        skipped=1,
    )

    row = connection.execute(
        "SELECT started_at, finished_at, taken, produced, skipped, status, error "
        "FROM flow_runs WHERE id = ?",
        (run_id,),
    ).fetchone()
    assert row is not None
    assert row["started_at"] == _NOW.isoformat()
    assert row["finished_at"] == _LATER.isoformat()
    assert (row["taken"], row["produced"], row["skipped"]) == (4, 3, 1)
    assert row["status"] == DONE
    assert row["error"] is None


def test_second_finish_run_keeps_the_first_close(connection: Connection) -> None:
    run_id = start_run(connection, _FLOW, now=_NOW)
    finish_run(connection, run_id, now=_LATER, status=DONE, taken=2, produced=2)

    finish_run(
        connection,
        run_id,
        now=_LATER + timedelta(hours=1),
        status=FAILED,
        taken=9,
        error="late",
    )

    row = connection.execute(
        "SELECT started_at, finished_at, taken, produced, status, error "
        "FROM flow_runs WHERE id = ?",
        (run_id,),
    ).fetchone()
    assert row is not None
    assert row["started_at"] == _NOW.isoformat()
    assert row["finished_at"] == _LATER.isoformat()
    assert (row["taken"], row["produced"]) == (2, 2)
    assert row["status"] == DONE
    assert row["error"] is None


def test_last_started_at_and_last_success_at_ignore_failed_runs(connection: Connection) -> None:
    done = start_run(connection, _FLOW, now=_NOW)
    finish_run(connection, done, now=_NOW + timedelta(minutes=5), status=DONE)
    failed = start_run(connection, _FLOW, now=_NOW + timedelta(minutes=10))
    finish_run(connection, failed, now=_NOW + timedelta(minutes=15), status=FAILED, error="boom")

    assert last_started_at(connection, _FLOW) == _NOW + timedelta(minutes=10)
    assert last_success_at(connection, _FLOW) == _NOW + timedelta(minutes=5)


def test_empty_tick_counts_as_a_success(connection: Connection) -> None:
    run_id = start_run(connection, _FLOW, now=_NOW)
    finish_run(connection, run_id, now=_LATER, status=EMPTY)

    assert last_success_at(connection, _FLOW) == _LATER


def test_missing_run_history_reads_as_none(connection: Connection) -> None:
    assert last_started_at(connection, "unknown") is None
    assert last_success_at(connection, "unknown") is None


def test_missing_flow_state_reads_as_none(connection: Connection) -> None:
    assert read_flow_state(connection, _FLOW) is None


def test_pause_creates_the_state_row(connection: Connection) -> None:
    pause_flow(connection, _FLOW, until=_LATER, reason="errors", now=_NOW)

    state = read_flow_state(connection, _FLOW)
    assert state is not None
    assert state.flow == _FLOW
    assert state.paused_until == _LATER
    assert state.pause_reason == "errors"
    assert state.last_success_at is None
    assert state.empty_streak == 0
    assert state.updated_at == _NOW


def test_pause_is_idempotent(connection: Connection) -> None:
    pause_flow(connection, _FLOW, until=_LATER, reason="errors", now=_NOW)
    pause_flow(connection, _FLOW, until=_LATER, reason="errors", now=_NOW)

    rows = connection.execute("SELECT COUNT(*) FROM flow_state").fetchone()
    assert rows is not None
    assert rows[0] == 1
    state = read_flow_state(connection, _FLOW)
    assert state is not None
    assert state.paused_until == _LATER
    assert state.pause_reason == "errors"


def test_resume_clears_the_pause(connection: Connection) -> None:
    pause_flow(connection, _FLOW, until=_LATER, reason="errors", now=_NOW)

    resume_flow(connection, _FLOW, now=_LATER)

    state = read_flow_state(connection, _FLOW)
    assert state is not None
    assert state.paused_until is None
    assert state.pause_reason is None
    assert state.updated_at == _LATER


def test_resume_without_a_row_creates_an_unpaused_state(connection: Connection) -> None:
    resume_flow(connection, _FLOW, now=_NOW)

    state = read_flow_state(connection, _FLOW)
    assert state is not None
    assert state.paused_until is None
    assert state.pause_reason is None


def test_mark_success_stores_the_time_and_resets_the_streak(connection: Connection) -> None:
    pause_flow(connection, _FLOW, until=_LATER, reason="errors", now=_NOW)
    connection.execute(
        "UPDATE flow_state SET empty_streak = 4 WHERE flow = ?",
        (_FLOW,),
    )
    connection.commit()

    mark_success(connection, _FLOW, now=_LATER)

    state = read_flow_state(connection, _FLOW)
    assert state is not None
    assert state.last_success_at == _LATER
    assert state.empty_streak == 0
    assert state.paused_until == _LATER
    assert state.pause_reason == "errors"
