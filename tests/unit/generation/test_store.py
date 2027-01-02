"""Generation store: schema, atomic transitions, failures, servers and cleanup."""

from __future__ import annotations

import importlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from content_factory.db.connection import connect
from content_factory.db.errors import IntegrityError
from content_factory.db.migrations.runner import applied_versions
from content_factory.schemas.database.port import Connection
from content_factory.services.generation import store

_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_LATER = _NOW + timedelta(minutes=10)
_SUPPLIER = "h3_video"


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[Connection]:
    """Open the migrated operational database of one test."""
    opened = connect(tmp_path / "db" / "db.sqlite3")
    try:
        yield opened
    finally:
        opened.close()


def _videos(count: int, *, prefix: str = "video") -> tuple[store.NewVideo, ...]:
    """Build ``count`` distinct planned videos with explicit keys."""
    return tuple(
        store.NewVideo(
            variant_id="main",
            prompt_key=f"scene-{index}",
            seed=1000 + index,
            length_frames=120,
            key=f"{prefix}-{index}",
        )
        for index in range(count)
    )


def _order(
    connection: Connection,
    *,
    count: int = 1,
    order_id: str = "order-1",
    supplier_id: str = _SUPPLIER,
    source: str = store.SOURCE_MANUAL,
    now: datetime = _NOW,
) -> store.GenOrder:
    """Create one running order with ``count`` explicit-key videos."""
    return store.create_order(
        connection,
        supplier_id=supplier_id,
        requested=count,
        source=source,
        videos=_videos(count, prefix=order_id),
        now=now,
        order_id=order_id,
    )


def _server(connection: Connection, *, server_id: str = "server-1", now: datetime = _NOW):
    """Create one renting server with a fixed price."""
    return store.create_server(
        connection,
        server_id=server_id,
        gpu="RTX 5090",
        price_per_hour=1.0,
        inet_up_cost=0.004,
        inet_down_cost=0.004,
        ssh_key="ssh-ed25519 test",
        now=now,
    )


def _submit(connection: Connection, key: str, *, server_id: str = "server-1") -> None:
    """Assign and submit one video, asserting both transitions."""
    video = store.get_video(connection, key)
    assert video is not None
    if video.server_id is None:
        assigned = store.assign_server(connection, server_id=server_id, limit=100)
        assert key in {item.key for item in assigned}
    else:
        assert video.server_id == server_id
    assert store.mark_submitted(
        connection, key=key, server_id=server_id, prompt_id=f"p-{key}", now=_NOW
    )


def _download(
    connection: Connection,
    key: str,
    *,
    size_bytes: int = 100,
    download_ms: int = 50,
    now: datetime = _NOW,
) -> None:
    """Download one submitted video, asserting the transition."""
    assert store.mark_downloaded(
        connection,
        key=key,
        file_path=f"generated/{key}.mp4",
        size_bytes=size_bytes,
        download_ms=download_ms,
        now=now,
    )


def _count(connection: Connection, sql: str, params: tuple[object, ...] = ()) -> int:
    """Return the first integer of one aggregate query."""
    row = connection.execute(sql, params).fetchone()
    assert row is not None
    return int(row[0])


def test_migration_creates_generation_tables_columns_and_indexes(
    connection: Connection,
) -> None:
    """Migration 0039 creates the four tables, their columns and indexes twice."""
    assert applied_versions(connection)[-1] == "0040"
    assert connection.columns("gen_orders") == {
        "id",
        "supplier_id",
        "requested",
        "status",
        "source",
        "stop_reason",
        "created_at",
        "stopped_at",
    }
    assert connection.columns("gen_videos") == {
        "key",
        "order_id",
        "supplier_id",
        "variant_id",
        "prompt_key",
        "seed",
        "length_frames",
        "status",
        "attempts",
        "server_id",
        "prompt_id",
        "file_path",
        "raw_id",
        "reject_reason",
        "failure_reason",
        "created_at",
        "submitted_at",
        "generation_started_at",
        "generation_finished_at",
        "downloaded_at",
        "checked_at",
        "size_bytes",
        "download_ms",
    }
    assert connection.columns("gen_servers") == {
        "id",
        "contract_id",
        "gpu",
        "status",
        "price_per_hour",
        "inet_up_cost",
        "inet_down_cost",
        "ip",
        "port",
        "ssh_key",
        "rented_at",
        "active_at",
        "last_health_at",
        "to_kill_at",
        "killed_at",
        "kill_reason",
        "items_assigned",
        "items_downloaded",
        "bytes",
        "cost_server_usd",
        "cost_inet_usd",
        "inet_gb",
    }
    assert connection.columns("gen_supplier_state") == {
        "supplier_id",
        "mode",
        "target",
        "threshold",
        "pause_reason",
        "last_error",
        "rent_fail_streak",
        "updated_at",
    }

    migration = importlib.import_module("content_factory.db.migrations.0039_generation_rework")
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
        "idx_gen_orders_supplier",
        "idx_gen_videos_queue",
        "idx_gen_videos_server",
        "idx_gen_videos_downloaded",
        "idx_gen_servers_contract",
    } <= indexes
    columns = {
        str(row["name"]): str(row["type"])
        for row in connection.execute("PRAGMA table_info(gen_videos)").fetchall()
    }
    assert columns["seed"] == "BIGINT"


def test_migration_keeps_ranges_and_rejects_bad_rows(connection: Connection) -> None:
    """The requested count, seed and frame length carry database checks."""
    order_insert = (
        "INSERT INTO gen_orders (id, supplier_id, requested, status, source, created_at) "
        "VALUES (?, ?, ?, 'running', 'manual', ?)"
    )
    with pytest.raises(IntegrityError):
        connection.execute(order_insert, ("bad", _SUPPLIER, 0, _NOW.isoformat()))

    video_insert = """
        INSERT INTO gen_videos (
            key, order_id, supplier_id, variant_id, prompt_key, seed,
            length_frames, status, created_at
        ) VALUES (?, 'order-1', ?, 'main', 'scene', ?, ?, 'queued', ?)
    """
    seed = 1000
    frames = 120
    moment = _NOW.isoformat()
    connection.execute(order_insert, ("order-1", _SUPPLIER, 1, moment))
    with pytest.raises(IntegrityError):
        connection.execute(video_insert, ("v1", _SUPPLIER, 0, frames, moment))
    with pytest.raises(IntegrityError):
        connection.execute(video_insert, ("v1", _SUPPLIER, 2**48, frames, moment))
    with pytest.raises(IntegrityError):
        connection.execute(video_insert, ("v1", _SUPPLIER, seed, 107, moment))
    with pytest.raises(IntegrityError):
        connection.execute(video_insert, ("v1", _SUPPLIER, seed, 133, moment))
    connection.execute(video_insert, ("v1", _SUPPLIER, seed, 108, moment))
    connection.execute(video_insert, ("v2", _SUPPLIER, 2**48 - 1, 132, moment))
    connection.commit()


def test_migration_removes_old_supplier_rows_and_keeps_consumer_rows(
    connection: Connection,
) -> None:
    """Supplier-owned queue and step rows are deleted; profile rows stay."""
    moment = _NOW.isoformat()
    items_insert = """
        INSERT INTO production_items (
            profile_id, variant_id, item_key, step_id, status, inputs, outputs,
            state, created_at, updated_at
        ) VALUES (?, 'main', ?, 'server', 'queued', '{}', '{}', '{}', ?, ?)
    """
    settings_insert = """
        INSERT INTO step_settings (profile_id, step, mode, updated_at)
        VALUES (?, 'generation', 'auto', ?)
    """
    state_insert = """
        INSERT INTO step_state (profile_id, step, updated_at)
        VALUES (?, 'generation', ?)
    """
    for owner, key in ((f"supplier/{_SUPPLIER}", "old"), ("dating/profile_1", "kept")):
        connection.execute(items_insert, (owner, key, moment, moment))
        connection.execute(settings_insert, (owner, moment))
        connection.execute(state_insert, (owner, moment))
    connection.commit()

    migration = importlib.import_module("content_factory.db.migrations.0039_generation_rework")
    migration.apply(connection)
    migration.apply(connection)
    connection.commit()

    for table in ("production_items", "step_settings", "step_state"):
        assert (
            _count(
                connection,
                f"SELECT COUNT(*) FROM {table} WHERE profile_id LIKE 'supplier/%'",
            )
            == 0
        )
        assert (
            _count(
                connection,
                f"SELECT COUNT(*) FROM {table} WHERE profile_id = 'dating/profile_1'",
            )
            == 1
        )


def test_create_order_writes_the_order_and_all_videos(connection: Connection) -> None:
    """One call inserts the order and its planned videos with a random key."""
    videos = (
        store.NewVideo(
            variant_id="main",
            prompt_key="scene-1",
            seed=1,
            length_frames=108,
            key="fixed",
        ),
        store.NewVideo(
            variant_id="alt",
            prompt_key="scene-2",
            seed=2**48 - 1,
            length_frames=132,
        ),
    )
    order = store.create_order(
        connection,
        supplier_id=_SUPPLIER,
        requested=2,
        source=store.SOURCE_AUTO,
        videos=videos,
        now=_NOW,
        order_id="order-1",
    )
    connection.commit()

    assert order == store.GenOrder(
        id="order-1",
        supplier_id=_SUPPLIER,
        requested=2,
        status=store.ORDER_RUNNING,
        source=store.SOURCE_AUTO,
        stop_reason=None,
        created_at=_NOW.isoformat(),
        stopped_at=None,
    )
    assert store.get_order(connection, "order-1") == order
    queued = store.queued_videos(connection, limit=10)
    assert len(queued) == 2
    by_seed = {video.seed: video for video in queued}
    assert set(by_seed) == {1, 2**48 - 1}
    fixed = by_seed[1]
    generated = by_seed[2**48 - 1]
    assert (fixed.key, fixed.variant_id, fixed.prompt_key) == ("fixed", "main", "scene-1")
    assert len(generated.key) == 32
    assert "-" not in generated.key
    assert all(video.status == store.VIDEO_QUEUED and video.attempts == 0 for video in queued)


def test_create_order_rejects_an_invalid_plan(connection: Connection) -> None:
    """Bad goals, keys, seeds, frames and sources raise before any insert."""
    valid = _videos(1)
    cases = [
        {"requested": 0, "videos": valid},
        {"requested": 2, "videos": valid},
        {"requested": 1, "videos": valid, "source": "bogus"},
        {
            "requested": 1,
            "videos": (
                store.NewVideo(
                    variant_id="main",
                    prompt_key="scene",
                    seed=0,
                    length_frames=120,
                    key="v",
                ),
            ),
        },
        {
            "requested": 1,
            "videos": (
                store.NewVideo(
                    variant_id="main",
                    prompt_key="scene",
                    seed=1,
                    length_frames=107,
                    key="v",
                ),
            ),
        },
        {
            "requested": 2,
            "videos": (
                store.NewVideo(
                    variant_id="main",
                    prompt_key="scene",
                    seed=1,
                    length_frames=120,
                    key="v",
                ),
                store.NewVideo(
                    variant_id="alt",
                    prompt_key="scene",
                    seed=2,
                    length_frames=120,
                    key="v",
                ),
            ),
        },
    ]
    for case in cases:
        with pytest.raises(ValueError):
            store.create_order(
                connection,
                supplier_id=_SUPPLIER,
                requested=case["requested"],
                source=case.get("source", store.SOURCE_MANUAL),
                videos=case["videos"],
                now=_NOW,
                order_id="order-1",
            )
    assert _count(connection, "SELECT COUNT(*) FROM gen_orders") == 0

    _order(connection, order_id="order-1")
    connection.commit()
    with pytest.raises(ValueError, match="уже существует"):
        _order(connection, order_id="order-1")


def test_queued_videos_only_lists_running_orders(connection: Connection) -> None:
    """Stopped orders and other suppliers never leak into the queue."""
    _order(connection, count=2, order_id="order-1")
    _order(connection, count=1, order_id="order-2")
    _order(connection, count=1, order_id="order-3", supplier_id="other")
    connection.execute(
        "UPDATE gen_orders SET status = ? WHERE id = ?", (store.ORDER_STOPPED, "order-2")
    )
    connection.commit()

    keys = {video.key for video in store.queued_videos(connection, limit=10)}
    assert keys == {"order-1-0", "order-1-1", "order-3-0"}
    assert store.queued_videos(connection, limit=10, supplier_id="other")[0].key == "order-3-0"
    assert store.queued_videos(connection, limit=10, supplier_id="nobody") == []
    assert store.queued_videos(connection, limit=0) == []


def test_assign_server_claims_each_video_once(connection: Connection) -> None:
    """A second assignment takes the next rows and never repeats a claim."""
    _server(connection)
    _order(connection, count=2)
    connection.commit()

    first = store.assign_server(connection, server_id="server-1", limit=1)
    second = store.assign_server(connection, server_id="server-1", limit=5)
    third = store.assign_server(connection, server_id="server-1", limit=5)
    connection.commit()

    assert len(first) == 1
    assert len(second) == 1
    assert third == []
    assert {first[0].key, second[0].key} == {"order-1-0", "order-1-1"}
    assert all(video.server_id == "server-1" for video in first + second)
    server = store.get_server(connection, "server-1")
    assert server is not None
    assert server.items_assigned == 2
    assert store.assign_server(connection, server_id="server-1", limit=0) == []


def test_release_server_frees_only_queued_bindings(connection: Connection) -> None:
    """A submitted video keeps its server; queued claims lose the binding."""
    _server(connection)
    _order(connection, count=2)
    connection.commit()
    store.assign_server(connection, server_id="server-1", limit=2)
    assert store.mark_submitted(
        connection, key="order-1-0", server_id="server-1", prompt_id="p-1", now=_NOW
    )
    connection.commit()

    assert store.release_server(connection, server_id="server-1") == 1
    connection.commit()
    submitted = store.get_video(connection, "order-1-0")
    queued = store.get_video(connection, "order-1-1")
    assert submitted is not None and queued is not None
    assert submitted.server_id == "server-1"
    assert queued.server_id is None
    assert store.release_server(connection, server_id="unknown") == 0


def test_submitted_and_generation_transitions_are_conditional(
    connection: Connection,
) -> None:
    """Only one flow wins a transition; the loser gets ``False``."""
    _server(connection)
    _order(connection)
    connection.commit()
    store.assign_server(connection, server_id="server-1", limit=1)
    connection.commit()

    assert store.mark_generation_started(connection, key="order-1-0", now=_NOW) is False
    assert (
        store.mark_submitted(
            connection,
            key="order-1-0",
            server_id="server-2",
            prompt_id="p-1",
            now=_NOW,
        )
        is False
    )
    assert store.mark_submitted(
        connection, key="order-1-0", server_id="server-1", prompt_id="p-1", now=_NOW
    )
    assert (
        store.mark_submitted(
            connection,
            key="order-1-0",
            server_id="server-1",
            prompt_id="p-1",
            now=_NOW,
        )
        is False
    )
    assert store.mark_generation_started(connection, key="order-1-0", now=_NOW)
    video = store.get_video(connection, "order-1-0")
    assert video is not None
    assert video.status == store.VIDEO_SUBMITTED
    assert (video.server_id, video.prompt_id) == ("server-1", "p-1")
    assert video.submitted_at == _NOW.isoformat()
    assert video.generation_started_at == _NOW.isoformat()
    connection.commit()


def test_download_records_the_file_and_server_metrics(connection: Connection) -> None:
    """A download stores the path, size, duration and server counters."""
    _server(connection)
    _order(connection)
    connection.commit()
    _submit(connection, "order-1-0")
    connection.commit()

    _download(connection, "order-1-0", size_bytes=555, download_ms=77, now=_LATER)
    assert (
        store.mark_downloaded(
            connection,
            key="order-1-0",
            file_path="generated/order-1-0.mp4",
            size_bytes=1,
            download_ms=1,
            now=_NOW,
        )
        is False
    )
    connection.commit()

    video = store.get_video(connection, "order-1-0")
    assert video is not None
    assert video.status == store.VIDEO_DOWNLOADED
    assert video.file_path == "generated/order-1-0.mp4"
    assert (video.size_bytes, video.download_ms) == (555, 77)
    assert video.downloaded_at == _LATER.isoformat()
    assert video.generation_finished_at == _LATER.isoformat()
    server = store.get_server(connection, "server-1")
    assert server is not None
    assert (server.items_downloaded, server.bytes) == (1, 555)
    with pytest.raises(ValueError):
        store.mark_downloaded(
            connection,
            key="order-1-0",
            file_path="generated/order-1-0.mp4",
            size_bytes=-1,
            download_ms=1,
            now=_NOW,
        )


def test_order_becomes_done_after_the_last_download(connection: Connection) -> None:
    """The order stays running until every requested video is downloaded."""
    _server(connection)
    _order(connection, count=2)
    connection.commit()
    _submit(connection, "order-1-0")
    _submit(connection, "order-1-1")
    connection.commit()

    _download(connection, "order-1-0")
    connection.commit()
    order = store.get_order(connection, "order-1")
    assert order is not None and order.status == store.ORDER_RUNNING

    _download(connection, "order-1-1")
    connection.commit()
    order = store.get_order(connection, "order-1")
    assert order is not None
    assert (order.status, order.stop_reason, order.stopped_at) == (
        store.ORDER_DONE,
        None,
        None,
    )


def test_checked_and_rejected_transitions_are_conditional(connection: Connection) -> None:
    """Only a downloaded video can be checked; the reason is limited."""
    _server(connection)
    _order(connection, count=2)
    connection.commit()
    _submit(connection, "order-1-0")
    _submit(connection, "order-1-1")
    connection.commit()

    assert store.mark_checked_ok(connection, key="order-1-0", raw_id="raw-1", now=_NOW) is False
    _download(connection, "order-1-0", now=_NOW)
    _download(connection, "order-1-1", now=_NOW)
    assert store.mark_checked_ok(connection, key="order-1-0", raw_id="raw-1", now=_LATER)
    assert store.mark_checked_ok(connection, key="order-1-0", raw_id="raw-2", now=_LATER) is False
    with pytest.raises(ValueError):
        store.mark_rejected(connection, key="order-1-1", reason="other", now=_LATER)
    assert store.mark_rejected(connection, key="order-1-1", reason=store.REJECT_CLEF, now=_LATER)
    assert (
        store.mark_rejected(connection, key="order-1-1", reason=store.REJECT_CHECK, now=_LATER)
        is False
    )
    connection.commit()

    checked = store.get_video(connection, "order-1-0")
    rejected = store.get_video(connection, "order-1-1")
    assert checked is not None and rejected is not None
    assert (checked.status, checked.raw_id) == (store.VIDEO_CHECKED_OK, "raw-1")
    assert checked.checked_at == _LATER.isoformat()
    assert (rejected.status, rejected.reject_reason) == (
        store.VIDEO_REJECTED,
        store.REJECT_CLEF,
    )
    assert rejected.checked_at == _LATER.isoformat()


def test_video_failure_retries_and_the_third_stops_the_order(connection: Connection) -> None:
    """Attempts 1 and 2 requeue; attempt 3 fails the video and stops the order."""
    _server(connection)
    _order(connection, count=2)
    connection.commit()
    _submit(connection, "order-1-0")
    _submit(connection, "order-1-1")
    _download(connection, "order-1-1")
    assert store.mark_checked_ok(connection, key="order-1-1", raw_id="raw-1", now=_NOW)
    connection.commit()

    first = store.register_video_failure(connection, key="order-1-0", reason="oom", now=_NOW)
    assert first == store.VideoFailure("order-1-0", "order-1", 1, False, False)
    video = store.get_video(connection, "order-1-0")
    assert video is not None
    assert (video.status, video.attempts, video.server_id, video.prompt_id) == (
        store.VIDEO_QUEUED,
        1,
        None,
        None,
    )
    assert video.failure_reason == "oom"

    second = store.register_video_failure(connection, key="order-1-0", reason="hang", now=_NOW)
    assert second == store.VideoFailure("order-1-0", "order-1", 2, False, False)
    third = store.register_video_failure(connection, key="order-1-0", reason="hang", now=_LATER)
    assert third == store.VideoFailure("order-1-0", "order-1", 3, True, True)
    assert (
        store.register_video_failure(connection, key="order-1-0", reason="again", now=_NOW) is None
    )
    connection.commit()

    failed = store.get_video(connection, "order-1-0")
    assert failed is not None
    assert (failed.status, failed.attempts) == (store.VIDEO_FAILED, 3)
    assert failed.failure_reason == "hang"
    order = store.get_order(connection, "order-1")
    assert order is not None
    assert (order.status, order.stop_reason, order.stopped_at) == (
        store.ORDER_STOPPED,
        store.ORDER_STOP_VIDEO_FAILED,
        _LATER.isoformat(),
    )
    kept = store.get_video(connection, "order-1-1")
    assert kept is not None and kept.status == store.VIDEO_CHECKED_OK
    progress = store.order_progress(connection, order_id="order-1")
    assert progress is not None and progress.downloaded == 1

    queued_result = store.register_video_failure(
        connection, key="order-1-1", reason="timeout", now=_NOW
    )
    assert queued_result is None


def test_failure_of_a_queued_video_counts_without_a_server(connection: Connection) -> None:
    """A submit failure while still queued increments the same counter."""
    _order(connection)
    connection.commit()
    result = store.register_video_failure(connection, key="order-1-0", reason="submit", now=_NOW)
    assert result == store.VideoFailure("order-1-0", "order-1", 1, False, False)
    connection.commit()
    video = store.get_video(connection, "order-1-0")
    assert video is not None
    assert (video.status, video.attempts, video.server_id) == (store.VIDEO_QUEUED, 1, None)


def test_requeue_server_videos_returns_submitted_work_without_attempts(
    connection: Connection,
) -> None:
    """Server failure returns submitted work to queued and clears its binding."""
    _server(connection)
    _order(connection, count=3)
    connection.commit()
    store.assign_server(connection, server_id="server-1", limit=3)
    for key in ("order-1-0", "order-1-1", "order-1-2"):
        assert store.mark_submitted(
            connection, key=key, server_id="server-1", prompt_id=f"p-{key}", now=_NOW
        )
    _download(connection, "order-1-2", now=_NOW)
    connection.commit()

    assert store.requeue_server_videos(connection, server_id="server-1") == 2
    connection.commit()

    for key in ("order-1-0", "order-1-1"):
        video = store.get_video(connection, key)
        assert video is not None
        assert video.status == store.VIDEO_QUEUED
        assert video.attempts == 0
        assert (video.server_id, video.prompt_id, video.submitted_at) == (None, None, None)
        assert (video.generation_started_at, video.generation_finished_at) == (None, None)
    queued = store.get_video(connection, "order-1-2")
    assert queued is not None
    assert queued.status == store.VIDEO_DOWNLOADED
    assert queued.server_id == "server-1"
    assert store.requeue_server_videos(connection, server_id="server-1") == 0


def test_rent_failure_streak_increments_and_resets(connection: Connection) -> None:
    """The rent counter starts at one, grows and resets after a success."""
    assert store.record_rent_failure(connection, supplier_id=_SUPPLIER, now=_NOW) == 1
    assert store.record_rent_failure(connection, supplier_id=_SUPPLIER, now=_NOW) == 2
    state = store.get_supplier_state(connection, _SUPPLIER)
    assert state is not None
    assert (state.mode, state.rent_fail_streak) == (store.SUPPLIER_PAUSED, 2)

    store.reset_rent_failures(connection, supplier_id=_SUPPLIER, now=_LATER)
    connection.commit()
    state = store.get_supplier_state(connection, _SUPPLIER)
    assert state is not None
    assert state.rent_fail_streak == 0
    assert state.updated_at == _LATER.isoformat()
    store.reset_rent_failures(connection, supplier_id="missing", now=_LATER)
    assert store.get_supplier_state(connection, "missing") is None


def test_supplier_state_keeps_the_goal_and_force_pause_sets_the_reason(
    connection: Connection,
) -> None:
    """Ensure creates the paused goal once; force pause keeps target and threshold."""
    assert store.get_supplier_state(connection, _SUPPLIER) is None
    created = store.ensure_supplier_state(
        connection, supplier_id=_SUPPLIER, target=50, threshold=10, now=_NOW
    )
    assert (created.mode, created.target, created.threshold) == (
        store.SUPPLIER_PAUSED,
        50,
        10,
    )
    kept = store.ensure_supplier_state(
        connection, supplier_id=_SUPPLIER, target=99, threshold=99, now=_LATER
    )
    assert (kept.target, kept.threshold) == (50, 10)

    paused = store.force_pause_supplier(
        connection,
        supplier_id=_SUPPLIER,
        reason=store.ORDER_STOP_VIDEO_FAILED,
        error="ComfyUI OOM",
        now=_LATER,
    )
    assert (paused.mode, paused.pause_reason, paused.last_error) == (
        store.SUPPLIER_PAUSED,
        store.ORDER_STOP_VIDEO_FAILED,
        "ComfyUI OOM",
    )
    assert (paused.target, paused.threshold) == (50, 10)
    connection.commit()

    created_missing = store.force_pause_supplier(
        connection, supplier_id="other", reason="balance", error="no funds", now=_NOW
    )
    assert (created_missing.target, created_missing.threshold) == (0, 0)
    with pytest.raises(ValueError):
        store.force_pause_supplier(
            connection, supplier_id=_SUPPLIER, reason="", error="x", now=_NOW
        )
    with pytest.raises(ValueError):
        store.force_pause_supplier(
            connection,
            supplier_id=_SUPPLIER,
            reason="video_failed",
            error="",
            now=_NOW,
        )


def test_server_lifecycle_transitions_and_metrics(connection: Connection) -> None:
    """A server walks renting, active, to_kill and killed only forward."""
    server = _server(connection)
    assert (server.status, server.rented_at, server.contract_id) == (
        store.SERVER_RENTING,
        _NOW.isoformat(),
        None,
    )
    assert store.bind_server_contract(
        connection, server_id="server-1", contract_id="contract-1", ip="1.2.3.4", port=22022
    )
    assert store.activate_server(connection, server_id="server-1", now=_NOW)
    assert store.activate_server(connection, server_id="server-1", now=_NOW) is False
    assert store.touch_server_health(connection, server_id="server-1", now=_LATER)
    assert store.request_server_kill(connection, server_id="server-1", reason="done", now=_LATER)
    assert (
        store.request_server_kill(connection, server_id="server-1", reason="again", now=_LATER)
        is False
    )
    assert store.finish_server_kill(
        connection,
        server_id="server-1",
        cost_server_usd=0.75,
        cost_inet_usd=0.02,
        inet_gb=5.0,
        now=_LATER,
    )
    assert (
        store.finish_server_kill(
            connection,
            server_id="server-1",
            cost_server_usd=1.0,
            cost_inet_usd=1.0,
            inet_gb=1.0,
            now=_LATER,
        )
        is False
    )
    connection.commit()

    killed = store.get_server(connection, "server-1")
    assert killed is not None
    assert killed.status == store.SERVER_KILLED
    assert killed.contract_id == "contract-1"
    assert (killed.ip, killed.port) == ("1.2.3.4", 22022)
    assert killed.active_at == _NOW.isoformat()
    assert killed.last_health_at == _LATER.isoformat()
    assert killed.to_kill_at == _LATER.isoformat()
    assert killed.killed_at == _LATER.isoformat()
    assert killed.kill_reason == "done"
    assert (killed.cost_server_usd, killed.cost_inet_usd, killed.inet_gb) == (
        0.75,
        0.02,
        5.0,
    )
    with pytest.raises(ValueError):
        store.create_server(
            connection,
            server_id="bad",
            gpu="RTX 5090",
            price_per_hour=-1,
            inet_up_cost=0,
            inet_down_cost=0,
            ssh_key="key",
            now=_NOW,
        )
    with pytest.raises(ValueError):
        store.bind_server_contract(
            connection, server_id="bad", contract_id="c", ip="1.1.1.1", port=0
        )
    with pytest.raises(ValueError):
        store.finish_server_kill(
            connection,
            server_id="server-1",
            cost_server_usd=0,
            cost_inet_usd=-1,
            inet_gb=0,
            now=_NOW,
        )


def test_server_contract_is_unique(connection: Connection) -> None:
    """Two server rows cannot bind the same Vast.ai contract."""
    _server(connection, server_id="server-1")
    _server(connection, server_id="server-2", now=_LATER)
    assert store.bind_server_contract(
        connection, server_id="server-1", contract_id="contract-1", ip="1.1.1.1", port=22
    )
    connection.commit()
    with pytest.raises(IntegrityError):
        store.bind_server_contract(
            connection, server_id="server-2", contract_id="contract-1", ip="2.2.2.2", port=22
        )


def test_active_server_is_the_newest_active_server_of_a_supplier(
    connection: Connection,
) -> None:
    """The supplier filter follows assigned videos; without it the newest wins."""
    _server(connection, server_id="server-1")
    assert store.activate_server(connection, server_id="server-1", now=_NOW)
    connection.commit()
    active = store.active_server(connection)
    assert active is not None and active.id == "server-1"
    assert store.active_server(connection, supplier_id=_SUPPLIER) is None

    _order(connection)
    store.assign_server(connection, server_id="server-1", limit=1)
    assert store.mark_submitted(
        connection, key="order-1-0", server_id="server-1", prompt_id="p", now=_NOW
    )
    connection.commit()
    supplier_server = store.active_server(connection, supplier_id=_SUPPLIER)
    assert supplier_server is not None and supplier_server.id == "server-1"

    _server(connection, server_id="server-2", now=_LATER)
    assert store.activate_server(connection, server_id="server-2", now=_LATER)
    connection.commit()
    newest = store.active_server(connection)
    assert newest is not None and newest.id == "server-2"
    assert store.active_server(connection, supplier_id="other") is None
    assert store.request_server_kill(connection, server_id="server-1", reason="kill", now=_LATER)
    connection.commit()
    assert store.active_server(connection, supplier_id=_SUPPLIER) is None


def test_order_progress_reports_downloaded_server_and_last_error(
    connection: Connection,
) -> None:
    """Progress counts downloaded-or-checked videos and reads the supplier error."""
    assert store.order_progress(connection, order_id="missing") is None
    _server(connection)
    assert store.activate_server(connection, server_id="server-1", now=_NOW)
    _order(connection, count=2)
    connection.commit()
    _submit(connection, "order-1-0")
    _submit(connection, "order-1-1")
    _download(connection, "order-1-0")
    connection.commit()

    progress = store.order_progress(connection, order_id="order-1")
    assert progress == store.OrderProgress(
        order_id="order-1",
        supplier_id=_SUPPLIER,
        requested=2,
        downloaded=1,
        status=store.ORDER_RUNNING,
        active_server_id="server-1",
        last_error=None,
    )
    store.force_pause_supplier(
        connection, supplier_id=_SUPPLIER, reason="balance", error="no funds", now=_LATER
    )
    progress = store.order_progress(connection, order_id="order-1")
    assert progress is not None and progress.last_error == "no funds"

    assert store.mark_checked_ok(connection, key="order-1-0", raw_id="raw-1", now=_LATER)
    _download(connection, "order-1-1", now=_LATER)
    assert store.mark_rejected(connection, key="order-1-1", reason=store.REJECT_CHECK, now=_LATER)
    connection.commit()
    progress = store.order_progress(connection, order_id="order-1")
    assert progress is not None
    assert (progress.downloaded, progress.status) == (2, store.ORDER_DONE)


def test_downloaded_videos_returns_only_unchecked_work(connection: Connection) -> None:
    """The checker list holds downloaded rows only and honours the limit."""
    _server(connection)
    _order(connection, count=2)
    connection.commit()
    _submit(connection, "order-1-0")
    _submit(connection, "order-1-1")
    _download(connection, "order-1-0", now=_NOW)
    _download(connection, "order-1-1", now=_LATER)
    connection.commit()

    assert [video.key for video in store.downloaded_videos(connection, limit=10)] == [
        "order-1-0",
        "order-1-1",
    ]
    assert store.downloaded_videos(connection, limit=0) == []
    assert store.mark_checked_ok(connection, key="order-1-0", raw_id="raw-1", now=_LATER)
    connection.commit()
    assert [video.key for video in store.downloaded_videos(connection, limit=10)] == ["order-1-1"]


def test_purge_deletes_only_killed_servers_older_than_the_retention(
    connection: Connection,
) -> None:
    """Server metrics older than 30 days go; active and recent rows stay."""
    for server_id, killed_at in (
        ("old", _NOW - timedelta(days=40)),
        ("recent", _NOW - timedelta(days=1)),
    ):
        _server(connection, server_id=server_id)
        assert store.request_server_kill(
            connection, server_id=server_id, reason="done", now=killed_at
        )
        assert store.finish_server_kill(
            connection,
            server_id=server_id,
            cost_server_usd=1.0,
            cost_inet_usd=0.1,
            inet_gb=1.0,
            now=killed_at,
        )
    _server(connection, server_id="active")
    assert store.activate_server(connection, server_id="active", now=_NOW)
    _server(connection, server_id="doomed")
    assert store.request_server_kill(
        connection, server_id="doomed", reason="idle", now=_NOW - timedelta(days=40)
    )
    connection.commit()

    assert store.purge_generation_older_than(connection, now=_NOW) == 1
    connection.commit()
    assert store.get_server(connection, "old") is None
    assert store.get_server(connection, "recent") is not None
    assert store.get_server(connection, "active") is not None
    assert store.get_server(connection, "doomed") is not None
    assert store.purge_generation_older_than(connection, now=_NOW) == 0
    with pytest.raises(ValueError):
        store.purge_generation_older_than(connection, now=_NOW, days=0)


def test_missing_rows_are_reported_as_none(connection: Connection) -> None:
    """Getters return ``None`` for an unknown identity."""
    assert store.get_order(connection, "missing") is None
    assert store.get_video(connection, "missing") is None
    assert store.get_server(connection, "missing") is None
    assert store.get_supplier_state(connection, "missing") is None
