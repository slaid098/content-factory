"""Generic production item queue, its journal and the migration 0034."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from content_factory.db import production_items as queue
from content_factory.db import production_state
from content_factory.db.connection import connect
from content_factory.db.migrations.runner import applied_versions

_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_LATER = _NOW + timedelta(minutes=31)
_PROFILE = "dating/profile_1"
_VARIANT = "main"
_ITEM = "item-1"
_STEP = "gen"


def _connect(tmp_path: Path) -> Any:
    return connect(tmp_path / "db" / "db.sqlite3")


def _enqueue(
    connection: Any,
    *,
    item_key: str = _ITEM,
    step_id: str = _STEP,
    variant_id: str = _VARIANT,
    profile_id: str = _PROFILE,
    now: datetime = _NOW,
    inputs: Any = None,
    state: Any = None,
) -> bool:
    return queue.enqueue(
        connection,
        profile_id=profile_id,
        variant_id=variant_id,
        item_key=item_key,
        step_id=step_id,
        inputs={"source": item_key} if inputs is None else inputs,
        state={} if state is None else state,
        now=now,
    )


def _claim(
    connection: Any,
    *,
    owner: str = "worker-1",
    limit: int = 10,
    now: datetime = _NOW,
    step_id: str | None = _STEP,
    variant_id: str | None = _VARIANT,
) -> list[queue.ProductionItem]:
    return queue.claim(
        connection,
        profile_id=_PROFILE,
        variant_id=variant_id,
        step_id=step_id,
        owner=owner,
        now=now,
        limit=limit,
    )


def test_migration_creates_tables_columns_and_indexes_idempotently(tmp_path: Path) -> None:
    """Migration 0034 creates both tables, their columns and indexes twice."""
    connection = _connect(tmp_path)
    try:
        assert applied_versions(connection)[-1] == "0040"
        assert connection.has_table("production_items")
        assert connection.has_table("production_item_journal")
        assert connection.columns("production_items") == {
            "profile_id",
            "variant_id",
            "item_key",
            "step_id",
            "status",
            "inputs",
            "outputs",
            "state",
            "reason",
            "error",
            "lease_owner",
            "lease_until",
            "leased_at",
            "created_at",
            "updated_at",
        }
        assert connection.columns("production_item_journal") == {
            "event_id",
            "profile_id",
            "variant_id",
            "item_key",
            "step_id",
            "event",
            "reason",
            "data",
            "created_at",
        }
        assert "attempts" not in connection.columns("production_items")
        assert "gave_up" not in connection.columns("production_items")
        migration = importlib.import_module("content_factory.db.migrations.0034_production_items")
        migration.apply(connection)
        migration.apply(connection)
        connection.commit()
        indexes = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert {
            "idx_production_items_queue",
            "idx_production_items_profile_created",
            "idx_production_item_journal_profile_created",
            "idx_production_item_journal_item",
        } <= indexes
    finally:
        connection.close()


def test_enqueue_is_idempotent_and_journals_once(tmp_path: Path) -> None:
    """A second enqueue leaves the row unchanged and writes no new event."""
    connection = _connect(tmp_path)
    try:
        assert _enqueue(connection, inputs={"a": 1}, state={"server": "s1"})
        assert not _enqueue(connection, inputs={"a": 2}, state={"server": "s2"})
        connection.commit()
        row = queue.get_item(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=_ITEM,
            step_id=_STEP,
        )
        assert row is not None
        assert row.status == queue.STATUS_QUEUED
        assert row.inputs == {"a": 1}
        assert row.state == {"server": "s1"}
        assert row.outputs == {}
        assert not hasattr(row, "attempts")
        assert row.lease_owner is None
        assert row.lease_until is None
        journal = queue.list_journal(connection, _PROFILE)
        assert [entry.event for entry in journal] == [queue.EVENT_ENQUEUED]
        assert journal[0].reason is None
        assert journal[0].data == {}
        assert row.created_at == row.updated_at == _NOW.isoformat()
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"inputs": []}, "inputs"),
        ({"inputs": {"bad": {1, 2}}}, "inputs"),
        ({"inputs": {1: "x"}}, "inputs"),
        ({"inputs": {"bad": float("nan")}}, "inputs"),
        ({"state": ["x"]}, "state"),
        ({"item_key": ""}, "item_key"),
        ({"item_key": "   "}, "item_key"),
    ],
)
def test_enqueue_rejects_invalid_inputs_and_identity(
    tmp_path: Path,
    kwargs: dict[str, Any],
    message: str,
) -> None:
    """Broken JSON mappings and blank identities leave no row behind."""
    connection = _connect(tmp_path)
    try:
        with pytest.raises(ValueError, match=message):
            _enqueue(connection, **kwargs)
        assert queue.list_items(connection, _PROFILE) == []
        assert queue.list_journal(connection, _PROFILE) == []
    finally:
        connection.close()


def test_step_id_is_an_arbitrary_string_not_an_enum(tmp_path: Path) -> None:
    """Any safe recipe step id can be stored without a schema migration."""
    connection = _connect(tmp_path)
    try:
        assert _enqueue(connection, step_id="custom-step_42")
        connection.commit()
        row = queue.get_item(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=_ITEM,
            step_id="custom-step_42",
        )
        assert row is not None
        assert row.step_id == "custom-step_42"
        assert queue.STATUSES == (
            "queued",
            "running",
            "done",
            "rejected",
            "failed",
        )
    finally:
        connection.close()


def test_claim_is_atomic_between_workers_and_respects_limit_and_order(
    tmp_path: Path,
) -> None:
    """Two connections never claim the same row and the oldest rows go first."""
    db_path = tmp_path / "db" / "db.sqlite3"
    first = connect(db_path)
    second = connect(db_path)
    try:
        _enqueue(first, item_key="c", now=_NOW + timedelta(seconds=2))
        _enqueue(first, item_key="a", now=_NOW)
        _enqueue(first, item_key="b", now=_NOW + timedelta(seconds=1))
        first.commit()

        claimed = _claim(first, owner="w1", limit=2, now=_NOW + timedelta(seconds=3))
        first.commit()
        assert [row.item_key for row in claimed] == ["a", "b"]
        assert all(row.status == queue.STATUS_RUNNING for row in claimed)
        assert all(row.lease_owner == "w1" for row in claimed)
        assert all(
            row.lease_until == (_NOW + timedelta(minutes=30, seconds=3)).isoformat()
            for row in claimed
        )

        other = _claim(second, owner="w2", limit=5, now=_NOW + timedelta(seconds=3))
        second.commit()
        assert [row.item_key for row in other] == ["c"]
        assert _claim(second, owner="w2", limit=5, now=_NOW + timedelta(seconds=3)) == []
        assert _claim(first, owner="w1", limit=0, now=_NOW) == []
        started = [
            entry
            for entry in queue.list_journal(first, _PROFILE)
            if entry.event == queue.EVENT_STARTED
        ]
        assert len(started) == 3
    finally:
        second.close()
        first.close()


def test_lease_expiry_releases_only_the_new_queue(tmp_path: Path) -> None:
    """Expired running rows return to queued and legacy rows stay untouched."""
    connection = _connect(tmp_path)
    try:
        _enqueue(connection, item_key="one", now=_NOW)
        _enqueue(connection, item_key="two", now=_NOW + timedelta(seconds=1))
        connection.execute(
            "INSERT INTO generator_items ("
            " run_id, profile, file, producer, type, status, updated_at"
            ") VALUES ('run-1', 'dating/profile_1', 'a.mp4', 'vast', 'video', "
            "'text_running', '2020-01-01T00:00:00+00:00')"
        )
        claimed = _claim(connection, owner="worker-1", limit=2, now=_NOW)
        connection.commit()
        assert len(claimed) == 2

        assert queue.release_stale(connection, now=_NOW, reason="stale") == 0
        released = queue.release_stale(connection, now=_LATER, reason="stale lease")
        connection.commit()
        assert released == 2

        for item_key in ("one", "two"):
            row = queue.get_item(
                connection,
                profile_id=_PROFILE,
                variant_id=_VARIANT,
                item_key=item_key,
                step_id=_STEP,
            )
            assert row is not None
            assert row.status == queue.STATUS_QUEUED
            assert row.reason == "stale lease"
            assert row.error == "stale lease"
            assert row.lease_owner is None
            assert row.lease_until is None
            assert row.leased_at is None
        retries = [
            entry
            for entry in queue.list_journal(connection, _PROFILE)
            if entry.event == queue.EVENT_RETRY
        ]
        assert len(retries) == 2
        assert all(entry.reason == "stale lease" for entry in retries)
        assert all(entry.data == {"stale": True} for entry in retries)
        legacy = connection.execute(
            "SELECT status FROM generator_items WHERE file = 'a.mp4'"
        ).fetchone()
        assert legacy is not None
        assert legacy["status"] == "text_running"
    finally:
        connection.close()


def test_conditional_transitions_do_not_overwrite_foreign_or_stale_rows(
    tmp_path: Path,
) -> None:
    """Owner and status checks reject a stale or foreign write with a warning."""
    connection = _connect(tmp_path)
    try:
        _enqueue(connection, item_key="one")
        _enqueue(connection, item_key="two")
        claimed = _claim(connection, owner="w1", limit=2, now=_NOW)
        connection.commit()
        row = claimed[0]

        assert not queue.mark_ok(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=row.item_key,
            step_id=_STEP,
            owner="w2",
            now=_NOW,
            outputs={"x": 1},
        )
        still_running = queue.get_item(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=row.item_key,
            step_id=_STEP,
        )
        assert still_running is not None
        assert still_running.status == queue.STATUS_RUNNING
        assert still_running.lease_owner == "w1"

        assert queue.mark_ok(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=row.item_key,
            step_id=_STEP,
            owner="w1",
            now=_NOW,
            outputs={"x": 1},
            final=True,
        )
        connection.commit()
        done = queue.get_item(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=row.item_key,
            step_id=_STEP,
        )
        assert done is not None
        assert done.status == queue.STATUS_DONE
        assert done.outputs == {"x": 1}
        assert done.lease_owner is None
        assert not queue.mark_failed(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=row.item_key,
            step_id=_STEP,
            owner="w1",
            now=_NOW,
            reason="поздно",
        )
        events = [
            entry.event for entry in queue.list_journal(connection, _PROFILE, item_key=row.item_key)
        ]
        assert events.count(queue.EVENT_OK) == 1
        assert events.count(queue.EVENT_DONE) == 1

        second = claimed[1]
        with pytest.raises(ValueError, match="причин"):
            queue.mark_rejected(
                connection,
                profile_id=_PROFILE,
                variant_id=_VARIANT,
                item_key=second.item_key,
                step_id=_STEP,
                owner="w1",
                now=_NOW,
                reason="  ",
            )
        assert queue.mark_retry(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=second.item_key,
            step_id=_STEP,
            owner="w1",
            now=_NOW,
            reason="временная ошибка",
        )
        connection.commit()
        retried = queue.get_item(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=second.item_key,
            step_id=_STEP,
        )
        assert retried is not None
        assert retried.status == queue.STATUS_QUEUED
        assert retried.reason == "временная ошибка"
        assert retried.lease_owner is None
        assert (
            queue.mark_rejected(
                connection,
                profile_id=_PROFILE,
                variant_id=_VARIANT,
                item_key=second.item_key,
                step_id=_STEP,
                owner="w1",
                now=_NOW,
                reason="не прошло",
            )
            is False
        )
        assert _claim(connection, owner="w2", limit=1, now=_NOW + timedelta(seconds=1))
        connection.commit()
        assert queue.mark_rejected(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=second.item_key,
            step_id=_STEP,
            owner="w2",
            now=_NOW + timedelta(seconds=2),
            reason="не прошло",
        )
        connection.commit()
        rejected = queue.get_item(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=second.item_key,
            step_id=_STEP,
        )
        assert rejected is not None
        assert rejected.status == queue.STATUS_REJECTED
        assert rejected.reason == "не прошло"
        events = [
            entry.event
            for entry in queue.list_journal(connection, _PROFILE, item_key=second.item_key)
        ]
        assert events.count(queue.EVENT_REJECTED) == 1
    finally:
        connection.close()


def test_advance_saves_outputs_and_enqueues_next_step_in_one_transaction(
    tmp_path: Path,
) -> None:
    """Advance finishes the step and creates the queued next step row."""
    connection = _connect(tmp_path)
    try:
        _enqueue(connection, inputs={"base": 1}, state={"server": "s1"})
        claimed = _claim(connection, owner="w1", limit=1, now=_NOW)
        connection.commit()
        row = claimed[0]

        assert queue.advance(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=row.item_key,
            step_id=_STEP,
            owner="w1",
            now=_NOW,
            outputs={"clip": "a.mp4"},
            next_step_id="post",
            next_inputs=row.inputs,
            next_state=row.state,
        )
        connection.commit()
        current = queue.get_item(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=row.item_key,
            step_id=_STEP,
        )
        following = queue.get_item(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=row.item_key,
            step_id="post",
        )
        assert current is not None
        assert current.status == queue.STATUS_DONE
        assert current.outputs == {"clip": "a.mp4"}
        assert following is not None
        assert following.status == queue.STATUS_QUEUED
        assert following.inputs == {"base": 1}
        assert following.state == {"server": "s1"}
        assert following.outputs == {}
        events = [
            (entry.step_id, entry.event) for entry in queue.list_journal(connection, _PROFILE)
        ]
        assert ("gen", queue.EVENT_OK) in events
        assert ("gen", queue.EVENT_ADVANCED) in events
        assert ("post", queue.EVENT_ENQUEUED) in events
        assert _claim(connection, owner="w2", limit=5, now=_NOW, step_id=_STEP) == []
    finally:
        connection.close()


def test_list_items_and_journal_sort_newest_first_with_limit(tmp_path: Path) -> None:
    """Read helpers exclude other profiles, sort newest first and honor limit."""
    connection = _connect(tmp_path)
    try:
        _enqueue(connection, item_key="old", now=_NOW)
        _enqueue(connection, item_key="middle", now=_NOW + timedelta(seconds=1))
        _enqueue(connection, item_key="new", now=_NOW + timedelta(seconds=2))
        _enqueue(
            connection,
            item_key="other-profile",
            profile_id="dating/profile_2",
            now=_NOW + timedelta(seconds=3),
        )
        queue.append_event(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key="old",
            step_id=_STEP,
            event="started",
            now=_NOW + timedelta(seconds=1),
            data={"n": 1},
        )
        queue.append_event(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key="old",
            step_id=_STEP,
            event="failed",
            reason="бито",
            now=_NOW + timedelta(seconds=5),
            data={"n": 2},
        )
        connection.commit()

        newest = queue.list_items(connection, _PROFILE, limit=2)
        assert [row.item_key for row in newest] == ["new", "middle"]
        assert queue.list_items(connection, _PROFILE, limit=0) == []
        assert [
            row.item_key
            for row in queue.list_items(connection, _PROFILE, status=queue.STATUS_QUEUED, limit=5)
        ] == ["new", "middle", "old"]
        journal = queue.list_journal(connection, _PROFILE, item_key="old")
        assert [entry.event for entry in journal] == ["failed", "started", "enqueued"]
        assert journal[0].reason == "бито"
        assert journal[0].data == {"n": 2}
        limited = queue.list_journal(connection, _PROFILE, limit=2)
        assert len(limited) == 2
        assert queue.list_journal(connection, _PROFILE, limit=0) == []
        assert queue.list_journal(connection, "missing/profile").__len__() == 0
        assert journal[0].created_at == (_NOW + timedelta(seconds=5)).isoformat()
    finally:
        connection.close()


def test_rewind_contract_returns_completed_steps_that_reference_it(tmp_path: Path) -> None:
    """A lost server rewinds its done producer rows to queued with empty outputs."""
    connection = _connect(tmp_path)
    try:
        _enqueue(connection, step_id="server", state={"server": {"contract_id": "c1"}})
        claimed = _claim(connection, owner="w1", limit=1, now=_NOW, step_id="server")
        connection.commit()
        assert len(claimed) == 1
        assert queue.mark_ok(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=_ITEM,
            step_id="server",
            owner="w1",
            now=_NOW,
            outputs={"server": {"contract_id": "c1"}},
        )
        connection.commit()
        _enqueue(connection, step_id="comfy", state={"server": {"contract_id": "c1"}})

        rewound = queue.rewind_contract(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=_ITEM,
            contract_id="c1",
            now=_NOW,
            reason="сервер потерян",
        )
        connection.commit()

        assert rewound == 1
        server_row = queue.get_item(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=_ITEM,
            step_id="server",
        )
        assert server_row is not None
        assert server_row.status == queue.STATUS_QUEUED
        assert server_row.outputs == {}
        assert server_row.state == {}
        assert server_row.reason == "сервер потерян"
        assert server_row.lease_owner is None
        comfy_row = queue.get_item(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key=_ITEM,
            step_id="comfy",
        )
        assert comfy_row is not None
        assert comfy_row.status == queue.STATUS_QUEUED
        retries = [
            entry
            for entry in queue.list_journal(connection, _PROFILE)
            if entry.step_id == "server" and entry.event == queue.EVENT_RETRY
        ]
        assert len(retries) == 1
        assert retries[0].data == {"contract_id": "c1"}
        assert (
            queue.rewind_contract(
                connection,
                profile_id=_PROFILE,
                variant_id=_VARIANT,
                item_key=_ITEM,
                contract_id="c1",
                now=_NOW,
                reason="сервер потерян",
            )
            == 0
        )
    finally:
        connection.close()


def test_contract_in_use_reads_unfinished_state_and_done_outputs(tmp_path: Path) -> None:
    """A contract referenced by another unfinished item keeps its server lease."""
    connection = _connect(tmp_path)
    try:
        _enqueue(
            connection,
            item_key="other",
            step_id="comfy",
            state={"server": {"contract_id": "c1"}},
        )
        assert production_state.contract_in_use(connection, "c1") is True
        assert (
            production_state.contract_in_use(
                connection, "c1", exclude={(_PROFILE, _VARIANT, "other")}
            )
            is False
        )

        _enqueue(connection, item_key="done", step_id="server")
        claimed = _claim(connection, owner="w1", limit=1, now=_NOW, step_id="server")
        connection.commit()
        assert [row.item_key for row in claimed] == ["done"]
        assert queue.mark_ok(
            connection,
            profile_id=_PROFILE,
            variant_id=_VARIANT,
            item_key="done",
            step_id="server",
            owner="w1",
            now=_NOW,
            outputs={"server": {"contract_id": "c2"}},
        )
        connection.commit()
        _enqueue(connection, item_key="done", step_id="comfy", inputs={})

        assert production_state.contract_in_use(connection, "c2") is True
        assert (
            production_state.contract_in_use(
                connection, "c2", exclude={(_PROFILE, _VARIANT, "done")}
            )
            is False
        )
        assert production_state.contract_in_use(connection, "missing") is False
    finally:
        connection.close()
