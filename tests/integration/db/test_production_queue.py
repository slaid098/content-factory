"""Generic production item queue and cube chain runner on SQLite and PostgreSQL.

The PostgreSQL cases use the shared ``pg`` fixture and are skipped unless
``CONTENT_FACTORY_TEST_DATABASE_URL`` points to a reachable test database.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from content_factory.db import production_items as queue
from content_factory.db.connection import connect
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.schemas.cubes.recipe import RecipeStep, RecipeVariant
from content_factory.schemas.database.port import Connection
from content_factory.services.cubes import CubeRegistry
from content_factory.services.cubes.runner import (
    EnqueueItem,
    enqueue_items,
    run_step_pass,
)

_NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
_PROFILE = "dating/profile_2"


@dataclass(frozen=True, slots=True)
class _Call:
    """Recorded cube invocation."""

    items: tuple[CubeItem, ...]
    config: Mapping[str, Any]
    context: CubeContext


class _Cube:
    """Cube returning fixed outputs or raising the configured error."""

    def __init__(
        self,
        name: str,
        handler: Callable[[tuple[CubeItem, ...]], CubeResult],
    ) -> None:
        self._passport = CubePassport(name=name, work_type=WorkType.LOCAL, description="fake")
        self._handler = handler
        self.calls: list[_Call] = []

    @property
    def passport(self) -> CubePassport:
        """Return the fake passport."""
        return self._passport

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Record the invocation and run the handler."""
        batch = tuple(items)
        self.calls.append(_Call(items=batch, config=config, context=context))
        return self._handler(batch)


def _cube(
    handler: Callable[[tuple[CubeItem, ...]], CubeResult],
    name: str = "fake",
) -> tuple[Any, _Cube]:
    cube = _Cube(name, handler)
    registry = CubeRegistry({name: (lambda: cube)})
    return registry.resolve(name), cube


def _variant(*steps: RecipeStep) -> RecipeVariant:
    return RecipeVariant(id="main", type=ContentType.VIDEO, steps=steps)


def _step(step_id: str, inputs: Mapping[str, Any] | None = None) -> RecipeStep:
    return RecipeStep(id=step_id, cube="fake", inputs={} if inputs is None else inputs)


def _outputs(items: tuple[CubeItem, ...], outputs: Mapping[str, Any]) -> CubeResult:
    return CubeResult(
        outcomes=tuple(
            CubeOutcome(key=item.key, status=CubeOutcomeStatus.OK, outputs=outputs)
            for item in items
        )
    )


def _row(
    connection: Connection,
    item_key: str,
    step_id: str,
    variant_id: str = "main",
) -> queue.ProductionItem | None:
    return queue.get_item(
        connection,
        profile_id=_PROFILE,
        variant_id=variant_id,
        item_key=item_key,
        step_id=step_id,
    )


def _exercise_chain(connection: Connection, tmp_path: Path) -> None:
    """Enqueue two items, run both steps and check rows and journal."""
    variant = _variant(
        _step("gen"),
        _step("post", inputs={"clip": {"$step": "gen", "output": "clip"}}),
    )
    gen_step, post_step = variant.steps
    report = enqueue_items(
        connection,
        _PROFILE,
        [variant],
        [
            EnqueueItem("a", {"source": "a"}, {"server": "s1"}),
            {"item_key": "b", "inputs": {"source": "b"}},
        ],
        _NOW,
    )
    assert report.created == 2
    again = enqueue_items(
        connection,
        _PROFILE,
        [variant],
        [EnqueueItem("a", {"source": "other"})],
        _NOW,
    )
    assert (again.created, again.skipped) == (0, 1)
    assert _row(connection, "a", "gen").inputs == {"source": "a"}  # type: ignore[union-attr]

    context = CubeContext(data_dir=tmp_path / "data", work_dir=tmp_path / "work")
    gen_cube, gen_recording = _cube(lambda items: _outputs(items, {"clip": "clip.mp4"}))
    first = run_step_pass(
        connection,
        _PROFILE,
        variant,
        gen_step,
        gen_cube,
        {"shared": True},
        context,
        10,
        _NOW,
    )
    assert (first.claimed, first.ok, first.failed, first.retry, first.released) == (
        2,
        2,
        0,
        0,
        0,
    )
    assert first.progressed is True
    assert first.code == "done"
    assert gen_recording.calls[0].config == {"shared": True}
    assert [item.key for item in gen_recording.calls[0].items] == ["a", "b"]
    assert _row(connection, "a", "post").status == queue.STATUS_QUEUED  # type: ignore[union-attr]
    assert _row(connection, "a", "post").state == {"server": "s1"}  # type: ignore[union-attr]
    assert _row(connection, "a", "gen").outputs == {"clip": "clip.mp4"}  # type: ignore[union-attr]

    seen: list[CubeItem] = []

    def post_handler(items: tuple[CubeItem, ...]) -> CubeResult:
        seen.extend(items)
        return _outputs(items, {"final": "out.mp4"})

    post_cube, _ = _cube(post_handler)
    second = run_step_pass(
        connection,
        _PROFILE,
        variant,
        post_step,
        post_cube,
        {},
        context,
        10,
        _NOW + timedelta(minutes=1),
    )
    assert (second.claimed, second.ok, second.code) == (2, 2, "done")
    assert [item.inputs for item in seen] == [
        {"source": "a", "clip": "clip.mp4"},
        {"source": "b", "clip": "clip.mp4"},
    ]
    assert _row(connection, "a", "gen").status == queue.STATUS_DONE  # type: ignore[union-attr]
    assert _row(connection, "a", "post").status == queue.STATUS_DONE  # type: ignore[union-attr]
    events = {
        (entry.item_key, entry.step_id, entry.event)
        for entry in queue.list_journal(connection, _PROFILE, limit=200)
    }
    assert ("a", "gen", queue.EVENT_ENQUEUED) in events
    assert ("a", "gen", queue.EVENT_STARTED) in events
    assert ("a", "gen", queue.EVENT_OK) in events
    assert ("a", "gen", queue.EVENT_ADVANCED) in events
    assert ("a", "post", queue.EVENT_ENQUEUED) in events
    assert ("a", "post", queue.EVENT_OK) in events
    assert ("a", "post", queue.EVENT_DONE) in events


def _exercise_lease_and_isolation(connection: Connection) -> None:
    """Stale leases of the new queue are released without touching legacy rows."""
    connection.execute(
        "INSERT INTO generator_items ("
        " run_id, profile, file, producer, type, status, updated_at"
        ") VALUES ('run-1', ?, 'legacy.mp4', 'vast', 'video', "
        "'text_running', '2020-01-01T00:00:00+00:00')",
        (_PROFILE,),
    )
    connection.commit()
    for index in range(3):
        queue.enqueue(
            connection,
            profile_id=_PROFILE,
            variant_id="main",
            item_key=f"item-{index}",
            step_id="gen",
            inputs={"index": index},
            now=_NOW,
        )
    connection.commit()
    claimed = queue.claim(
        connection,
        profile_id=_PROFILE,
        variant_id="main",
        step_id="gen",
        owner="worker-1",
        now=_NOW,
        limit=2,
        lease_ttl=timedelta(minutes=1),
    )
    connection.commit()
    assert [row.item_key for row in claimed] == ["item-0", "item-1"]
    assert queue.release_stale(connection, now=_NOW, reason="stale") == 0
    released = queue.release_stale(
        connection,
        now=_NOW + timedelta(minutes=2),
        reason="stale lease",
        profile_id=_PROFILE,
        variant_id="main",
        step_id="gen",
    )
    connection.commit()
    assert released == 2
    legacy = connection.execute(
        "SELECT status FROM generator_items WHERE file = 'legacy.mp4'"
    ).fetchone()
    assert legacy is not None
    assert legacy["status"] == "text_running"
    for index in (0, 1):
        row = _row(connection, f"item-{index}", "gen")
        assert row is not None
        assert row.status == queue.STATUS_QUEUED
        assert row.reason == "stale lease"
        assert row.error == "stale lease"
        assert row.lease_owner is None
    assert _row(connection, "item-2", "gen").status == queue.STATUS_QUEUED  # type: ignore[union-attr]
    assert (
        connection.execute("SELECT COUNT(*) AS n FROM generator_items").fetchone()["n"] == 1  # type: ignore[index]
    )


def _exercise_transitions(connection: Connection) -> None:
    """Conditional transitions check status and owner and advance atomically."""
    variant = "transitions"
    queue.enqueue(
        connection,
        profile_id=_PROFILE,
        variant_id=variant,
        item_key="x",
        step_id="gen",
        inputs={"n": 1},
        now=_NOW,
    )
    connection.commit()
    claimed = queue.claim(
        connection,
        profile_id=_PROFILE,
        variant_id=variant,
        step_id="gen",
        owner="w1",
        now=_NOW,
        limit=1,
    )
    connection.commit()
    assert len(claimed) == 1
    assert claimed[0].item_key == "x"
    assert not queue.mark_ok(
        connection,
        profile_id=_PROFILE,
        variant_id=variant,
        item_key="x",
        step_id="gen",
        owner="w2",
        now=_NOW,
        outputs={"bad": 1},
    )
    assert (
        _row(connection, "x", "gen", variant).status  # type: ignore[union-attr]
        == queue.STATUS_RUNNING
    )
    assert queue.advance(
        connection,
        profile_id=_PROFILE,
        variant_id=variant,
        item_key="x",
        step_id="gen",
        owner="w1",
        now=_NOW,
        outputs={"clip": "x.mp4"},
        next_step_id="post",
        next_inputs={"n": 1},
    )
    connection.commit()
    assert _row(connection, "x", "gen", variant).outputs == {"clip": "x.mp4"}  # type: ignore[union-attr]
    assert (
        _row(connection, "x", "gen", variant).status  # type: ignore[union-attr]
        == queue.STATUS_DONE
    )
    following = _row(connection, "x", "post", variant)
    assert following is not None
    assert following.status == queue.STATUS_QUEUED
    assert following.inputs == {"n": 1}
    journal = queue.list_journal(
        connection,
        _PROFILE,
        variant_id=variant,
        item_key="x",
        limit=10,
    )
    assert len(journal) == 5
    limited = queue.list_journal(
        connection,
        _PROFILE,
        variant_id=variant,
        item_key="x",
        limit=2,
    )
    assert len(limited) == 2


def _exercise_concurrent_claim(connection: Connection, db_path: Path) -> None:
    """Two workers claim disjoint rows from the same queue."""
    for index in range(6):
        queue.enqueue(
            connection,
            profile_id=_PROFILE,
            variant_id="concurrent",
            item_key=f"c-{index}",
            step_id="gen",
            inputs={"index": index},
            now=_NOW,
        )
    connection.commit()

    def worker(owner: str) -> set[str]:
        with connect(db_path) as claimed_connection:
            rows = queue.claim(
                claimed_connection,
                profile_id=_PROFILE,
                variant_id="concurrent",
                step_id="gen",
                owner=owner,
                now=_NOW,
                limit=3,
            )
            claimed_connection.commit()
            return {row.item_key for row in rows}

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(worker, ("w1", "w2"))
    assert len(first) == 3
    assert len(second) == 3
    assert not first & second
    assert len(first | second) == 6


def test_production_queue_chain_on_sqlite(tmp_path: Path) -> None:
    """Enqueue, step pass, chain advance and journal work on SQLite."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        _exercise_chain(connection, tmp_path)
        _exercise_lease_and_isolation(connection)
    finally:
        connection.close()


def test_production_queue_transitions_and_concurrent_claim_on_sqlite(tmp_path: Path) -> None:
    """Conditional transitions and parallel claims work on SQLite."""
    db_path = tmp_path / "db" / "db.sqlite3"
    connection = connect(db_path)
    try:
        _exercise_transitions(connection)
        _exercise_concurrent_claim(connection, db_path)
    finally:
        connection.close()


def test_production_queue_chain_on_postgres(pg: Path, tmp_path: Path) -> None:
    """The same chain and JSON roundtrip work on PostgreSQL."""
    connection = connect(pg)
    try:
        _exercise_chain(connection, tmp_path)
    finally:
        connection.close()


def test_production_queue_lease_transitions_and_claim_on_postgres(pg: Path) -> None:
    """Leases, conditional transitions and parallel claims work on PostgreSQL."""
    connection = connect(pg)
    try:
        _exercise_lease_and_isolation(connection)
        _exercise_transitions(connection)
        _exercise_concurrent_claim(connection, pg)
    finally:
        connection.close()
