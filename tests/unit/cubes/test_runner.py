"""Service enqueueing and cube step runner over the production item queue."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from content_factory.db import production_items as queue
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.exceptions.cubes import CubePermanentError, CubeTransientError
from content_factory.exceptions.generator import ProfileError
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
from content_factory.schemas.cubes.recipe import (
    PlannedStep,
    RecipePlan,
    RecipeStep,
    RecipeVariant,
)
from content_factory.services.cubes import CubeRegistry
from content_factory.services.cubes.runner import (
    EnqueueItem,
    EnqueueReport,
    enqueue_items,
    run_step_pass,
)

_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_PROFILE = "dating/profile_1"


@dataclass(frozen=True, slots=True)
class _CubeCall:
    """One recorded cube.run invocation."""

    items: tuple[CubeItem, ...]
    config: Mapping[str, Any]
    context: CubeContext


class _RecordingCube:
    """Cube whose batch result is produced by a test callback."""

    def __init__(
        self,
        name: str,
        handler: Callable[[tuple[CubeItem, ...]], CubeResult | object],
    ) -> None:
        self._passport = CubePassport(name=name, work_type=WorkType.LOCAL, description="fake")
        self._handler = handler
        self.calls: list[_CubeCall] = []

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
    ) -> Any:
        """Record the invocation and delegate the result to the test callback."""
        batch = tuple(items)
        self.calls.append(_CubeCall(items=batch, config=config, context=context))
        return self._handler(batch)


def _fake_cube(
    handler: Callable[[tuple[CubeItem, ...]], CubeResult | object],
    *,
    name: str = "fake",
) -> tuple[Any, _RecordingCube]:
    cube = _RecordingCube(name, handler)
    registry = CubeRegistry({name: (lambda: cube)})
    return registry.resolve(name), cube


def _step(
    step_id: str = "gen",
    *,
    inputs: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> RecipeStep:
    return RecipeStep(
        id=step_id,
        cube="fake",
        inputs={} if inputs is None else inputs,
        config={} if config is None else config,
    )


def _variant(*steps: RecipeStep, variant_id: str = "main") -> RecipeVariant:
    return RecipeVariant(id=variant_id, type=ContentType.VIDEO, steps=steps)


def _context(tmp_path: Path) -> CubeContext:
    return CubeContext(data_dir=tmp_path / "data", work_dir=tmp_path / "work")


def _ok_handler(
    outputs: Mapping[str, Any] | None = None,
) -> Callable[[tuple[CubeItem, ...]], CubeResult]:
    """Return a handler that reports ok for every item with fixed outputs."""
    value = {} if outputs is None else outputs

    def handler(items: tuple[CubeItem, ...]) -> CubeResult:
        return CubeResult(
            outcomes=tuple(
                CubeOutcome(key=item.key, status=CubeOutcomeStatus.OK, outputs=value)
                for item in items
            )
        )

    return handler


def _enqueue_one(
    connection: Any,
    variant: RecipeVariant,
    *,
    item_key: str = "item-1",
    inputs: Mapping[str, Any] | None = None,
    state: Mapping[str, Any] | None = None,
) -> None:
    enqueue_items(
        connection,
        _PROFILE,
        [variant],
        [EnqueueItem(item_key, {} if inputs is None else inputs, {} if state is None else state)],
        _NOW,
    )


def _row(connection: Any, item_key: str, step_id: str, variant_id: str = "main") -> Any:
    return queue.get_item(
        connection,
        profile_id=_PROFILE,
        variant_id=variant_id,
        item_key=item_key,
        step_id=step_id,
    )


def test_enqueue_items_creates_first_step_for_each_variant_and_item_idempotently(
    tmp_path: Path,
) -> None:
    """Every item gets one queued first-step row per variant; repeat is ignored."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variants = [
            _variant(_step("gen"), _step("post"), variant_id="main"),
            _variant(_step("gen"), variant_id="alt"),
        ]
        items = [
            EnqueueItem("a", {"x": 1}, {"server": "s1"}),
            {"item_key": "b", "inputs": {"x": 2}},
        ]
        first = enqueue_items(connection, _PROFILE, variants, items, _NOW)
        assert first.created == 4
        assert first.skipped == 0
        second = enqueue_items(connection, _PROFILE, variants, items, _NOW)
        assert second.created == 0
        assert second.skipped == 4
        rows = queue.list_items(connection, _PROFILE, limit=50)
        assert len(rows) == 4
        assert {row.step_id for row in rows} == {"gen"}
        assert {row.status for row in rows} == {queue.STATUS_QUEUED}
        one = _row(connection, "a", "gen")
        assert one is not None
        assert one.inputs == {"x": 1}
        assert one.state == {"server": "s1"}

        selected = enqueue_items(
            connection,
            _PROFILE,
            variants,
            [EnqueueItem("c", {"x": 3})],
            _NOW,
            selected_variants=["alt"],
        )
        assert selected.created == 1
        assert _row(connection, "c", "gen", variant_id="alt") is not None
        assert _row(connection, "c", "gen", variant_id="main") is None
        journal = queue.list_journal(connection, _PROFILE, limit=50)
        assert [entry.event for entry in journal].count(queue.EVENT_ENQUEUED) == 5
    finally:
        connection.close()


def test_enqueue_items_accepts_dry_run_plan_and_empty_items(tmp_path: Path) -> None:
    """A RecipePlan enqueues like a variant; an empty item list writes nothing."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        plan = RecipePlan(
            variant_id="main",
            type=ContentType.VIDEO,
            steps=(PlannedStep(id="gen", cube="fake", work_type=WorkType.LOCAL),),
        )
        assert enqueue_items(connection, _PROFILE, [plan], [], _NOW) == EnqueueReport()
        created = enqueue_items(
            connection,
            _PROFILE,
            [plan],
            [EnqueueItem("a", {"x": 1})],
            _NOW,
        )
        assert created.created == 1
        assert _row(connection, "a", "gen") is not None
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("variants", "selected", "message"),
    [
        ([], None, "вариант|рецепт|пуст"),
        ([_variant()], None, "steps"),
        ([_variant(_step("gen"), variant_id="main")], ["missing"], "неизвест"),
        ([_variant(_step("gen"), variant_id="main")], [], "не выбран"),
        (
            [
                _variant(_step("gen"), variant_id="main"),
                _variant(_step("gen"), variant_id="main"),
            ],
            None,
            "повтор",
        ),
    ],
)
def test_enqueue_items_rejects_broken_recipe_and_unknown_variant(
    tmp_path: Path,
    variants: list[RecipeVariant],
    selected: list[str] | None,
    message: str,
) -> None:
    """Empty recipes, empty steps, duplicate and unknown variants are errors."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        with pytest.raises(ProfileError, match=message):
            enqueue_items(
                connection,
                _PROFILE,
                variants,
                [EnqueueItem("a", {"x": 1})],
                _NOW,
                selected_variants=selected,
            )
        assert queue.list_items(connection, _PROFILE) == []
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("item", "message"),
    [
        (EnqueueItem("", {}), "item_key"),
        (EnqueueItem("a", []), "inputs"),  # type: ignore[arg-type]
        (EnqueueItem("a", {"bad": object()}), "inputs"),
        ({"item_key": 1, "inputs": {}}, "item_key"),
        ({"inputs": {}}, "item_key"),
        ({"item_key": "a", "inputs": [], "state": {}}, "inputs"),
        ({"item_key": "a", "inputs": {}, "state": []}, "state"),
    ],
)
def test_enqueue_items_validates_items_before_writing(
    tmp_path: Path,
    item: Any,
    message: str,
) -> None:
    """A broken item aborts the whole call without any partial row."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        with pytest.raises(ValueError, match=message):
            enqueue_items(
                connection,
                _PROFILE,
                [_variant(_step("gen"))],
                [EnqueueItem("good", {"x": 1}), item],
                _NOW,
            )
        assert queue.list_items(connection, _PROFILE) == []
        assert queue.list_journal(connection, _PROFILE) == []
    finally:
        connection.close()


def test_enqueue_items_rejects_duplicate_item_key_before_writing(tmp_path: Path) -> None:
    """Duplicate item keys in one call are rejected before the first insert."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        with pytest.raises(ValueError, match="повтор item_key"):
            enqueue_items(
                connection,
                _PROFILE,
                [_variant(_step("gen"))],
                [EnqueueItem("dup", {"x": 1}), EnqueueItem("dup", {"x": 2})],
                _NOW,
            )
        assert queue.list_items(connection, _PROFILE) == []
    finally:
        connection.close()


def test_empty_claim_and_non_positive_limit_never_call_the_cube(tmp_path: Path) -> None:
    """An empty queue and limit <= 0 return idle without invoking cube.run."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variant = _variant(_step("gen"))
        step = variant.steps[0]
        calls: list[str] = []

        def fail(_items: tuple[CubeItem, ...]) -> CubeResult:
            calls.append("called")
            raise AssertionError("cube must not be called")

        cube, _ = _fake_cube(fail)
        report = run_step_pass(
            connection,
            _PROFILE,
            variant,
            step,
            cube,
            {},
            _context(tmp_path),
            5,
            _NOW,
        )
        assert report.claimed == 0
        assert report.code == "idle"
        assert report.progressed is False
        _enqueue_one(connection, variant)
        limited = run_step_pass(
            connection,
            _PROFILE,
            variant,
            step,
            cube,
            {},
            _context(tmp_path),
            0,
            _NOW,
        )
        assert limited.claimed == 0
        assert limited.code == "idle"
        assert calls == []
        assert _row(connection, "item-1", "gen") is not None
        assert _row(connection, "item-1", "gen").status == queue.STATUS_QUEUED
    finally:
        connection.close()


def test_budget_leaves_remaining_rows_untouched(tmp_path: Path) -> None:
    """A pass claims at most limit rows; the rest stay queued for later."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variant = _variant(_step("gen"))
        step = variant.steps[0]
        enqueue_items(
            connection,
            _PROFILE,
            [variant],
            [EnqueueItem("a", {"x": 1}), EnqueueItem("b", {"x": 2}), EnqueueItem("c", {"x": 3})],
            _NOW,
        )
        cube, recording = _fake_cube(_ok_handler())
        first = run_step_pass(
            connection,
            _PROFILE,
            variant,
            step,
            cube,
            {"shared": True},
            _context(tmp_path),
            2,
            _NOW,
        )
        assert first.claimed == 2
        assert first.ok == 2
        assert first.code == "done"
        assert first.progressed is True
        assert len(recording.calls) == 1
        assert [item.key for item in recording.calls[0].items] == ["a", "b"]
        assert recording.calls[0].config == {"shared": True}
        remaining = _row(connection, "c", "gen")
        assert remaining is not None
        assert remaining.status == queue.STATUS_QUEUED
        assert remaining.outputs == {}
        assert _row(connection, "a", "gen").status == queue.STATUS_DONE
        second = run_step_pass(
            connection,
            _PROFILE,
            variant,
            step,
            cube,
            {},
            _context(tmp_path),
            2,
            _NOW,
        )
        assert second.claimed == 1
        assert second.ok == 1
        assert [item.key for item in recording.calls[1].items] == ["c"]
    finally:
        connection.close()


def test_ok_advances_next_step_queued_without_running_it_in_same_pass(
    tmp_path: Path,
) -> None:
    """ok stores outputs, enqueues the next step and completes on the last one."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variant = _variant(_step("gen"), _step("post"))
        gen_step, post_step = variant.steps
        _enqueue_one(
            connection,
            variant,
            inputs={"base": 1},
            state={"server": "s1"},
        )
        context = _context(tmp_path)
        gen_cube, gen_recording = _fake_cube(
            lambda items: CubeResult(
                outcomes=tuple(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.OK,
                        outputs={"clip": "a.mp4"},
                    )
                    for item in items
                )
            )
        )
        report = run_step_pass(
            connection,
            _PROFILE,
            variant,
            gen_step,
            gen_cube,
            {"k": 1},
            context,
            5,
            _NOW,
        )
        assert report.claimed == 1
        assert report.ok == 1
        assert report.code == "done"
        assert len(gen_recording.calls) == 1
        assert gen_recording.calls[0].config == {"k": 1}
        passed_context = gen_recording.calls[0].context
        assert passed_context.data_dir == context.data_dir
        assert passed_context.work_dir == context.work_dir
        assert passed_context.state is context.state
        assert passed_context.owner_id == _PROFILE
        assert passed_context.variant_id == variant.id
        assert passed_context.step_id == gen_step.id
        assert passed_context.content_type == "video"
        gen_row = _row(connection, "item-1", "gen")
        post_row = _row(connection, "item-1", "post")
        assert gen_row is not None
        assert gen_row.status == queue.STATUS_DONE
        assert gen_row.outputs == {"clip": "a.mp4"}
        assert gen_row.lease_owner is None
        assert post_row is not None
        assert post_row.status == queue.STATUS_QUEUED
        assert post_row.inputs == {"base": 1}
        assert post_row.state == {"server": "s1"}
        events = [
            (entry.step_id, entry.event) for entry in queue.list_journal(connection, _PROFILE)
        ]
        assert ("gen", queue.EVENT_OK) in events
        assert ("gen", queue.EVENT_ADVANCED) in events
        assert ("post", queue.EVENT_ENQUEUED) in events

        post_cube, post_recording = _fake_cube(
            lambda items: CubeResult(
                outcomes=tuple(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.OK,
                        outputs={"final": "a.mp4"},
                    )
                    for item in items
                )
            )
        )
        final = run_step_pass(
            connection,
            _PROFILE,
            variant,
            post_step,
            post_cube,
            {},
            context,
            5,
            _NOW,
        )
        assert final.ok == 1
        assert final.code == "done"
        assert [item.key for item in post_recording.calls[0].items] == ["item-1"]
        post_done = _row(connection, "item-1", "post")
        assert post_done is not None
        assert post_done.status == queue.STATUS_DONE
        assert post_done.outputs == {"final": "a.mp4"}
        assert _row(connection, "item-1", "gen").status == queue.STATUS_DONE
        final_events = [
            entry.event for entry in queue.list_journal(connection, _PROFILE, step_id="post")
        ]
        assert queue.EVENT_OK in final_events
        assert queue.EVENT_DONE in final_events
    finally:
        connection.close()


def test_rejected_stops_chain_with_reason(tmp_path: Path) -> None:
    """A rejected outcome saves the reason and creates no next step row."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variant = _variant(_step("gen"), _step("post"))
        gen_step = variant.steps[0]
        _enqueue_one(connection, variant)
        cube, recording = _fake_cube(
            lambda items: CubeResult(
                outcomes=tuple(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.REJECTED,
                        reason="дубль",
                    )
                    for item in items
                )
            )
        )
        report = run_step_pass(
            connection,
            _PROFILE,
            variant,
            gen_step,
            cube,
            {},
            _context(tmp_path),
            5,
            _NOW,
        )
        assert report.claimed == 1
        assert report.rejected == 1
        assert report.code == "partial"
        assert report.progressed is True
        assert len(recording.calls) == 1
        row = _row(connection, "item-1", "gen")
        assert row is not None
        assert row.status == queue.STATUS_REJECTED
        assert row.reason == "дубль"
        assert _row(connection, "item-1", "post") is None
        journal = queue.list_journal(connection, _PROFILE, step_id="gen")
        rejected = [entry for entry in journal if entry.event == queue.EVENT_REJECTED]
        assert len(rejected) == 1
        assert rejected[0].reason == "дубль"
    finally:
        connection.close()


def test_failed_stops_chain_with_reason(tmp_path: Path) -> None:
    """A failed outcome marks the row failed with reason and stops the chain."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variant = _variant(_step("gen"), _step("post"))
        gen_step = variant.steps[0]
        _enqueue_one(connection, variant)
        cube, _ = _fake_cube(
            lambda items: CubeResult(
                outcomes=tuple(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.FAILED,
                        reason="битый вход",
                    )
                    for item in items
                )
            )
        )
        report = run_step_pass(
            connection,
            _PROFILE,
            variant,
            gen_step,
            cube,
            {},
            _context(tmp_path),
            5,
            _NOW,
        )
        assert report.failed == 1
        assert report.code == "failed"
        assert report.progressed is False
        row = _row(connection, "item-1", "gen")
        assert row is not None
        assert row.status == queue.STATUS_FAILED
        assert row.reason == "битый вход"
        assert _row(connection, "item-1", "post") is None
        journal = queue.list_journal(connection, _PROFILE, step_id="gen")
        assert any(
            entry.event == queue.EVENT_FAILED and entry.reason == "битый вход" for entry in journal
        )
    finally:
        connection.close()


def test_retry_returns_to_queue_without_attempt_limit_and_succeeds_next_tick(
    tmp_path: Path,
) -> None:
    """A temporary retry keeps no attempt counter and is claimed again later."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variant = _variant(_step("gen"))
        step = variant.steps[0]
        _enqueue_one(connection, variant)
        mode = {"fail": True}

        def handler(items: tuple[CubeItem, ...]) -> CubeResult:
            if mode["fail"]:
                return CubeResult(
                    outcomes=tuple(
                        CubeOutcome(
                            key=item.key,
                            status=CubeOutcomeStatus.RETRY,
                            reason="сеть",
                        )
                        for item in items
                    )
                )
            return CubeResult(
                outcomes=tuple(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.OK,
                        outputs={"done": True},
                    )
                    for item in items
                )
            )

        cube, recording = _fake_cube(handler)
        first = run_step_pass(
            connection,
            _PROFILE,
            variant,
            step,
            cube,
            {},
            _context(tmp_path),
            5,
            _NOW,
        )
        assert first.retry == 1
        assert first.progressed is False
        assert first.code == "retry"
        row = _row(connection, "item-1", "gen")
        assert row is not None
        assert row.status == queue.STATUS_QUEUED
        assert row.reason == "сеть"
        assert row.lease_owner is None
        assert not hasattr(row, "attempts")
        mode["fail"] = False
        second = run_step_pass(
            connection,
            _PROFILE,
            variant,
            step,
            cube,
            {},
            _context(tmp_path),
            5,
            _NOW + timedelta(minutes=1),
        )
        assert second.ok == 1
        assert second.code == "done"
        assert len(recording.calls) == 2
        done = _row(connection, "item-1", "gen")
        assert done is not None
        assert done.status == queue.STATUS_DONE
        assert done.outputs == {"done": True}
        journal = queue.list_journal(connection, _PROFILE)
        assert [entry.event for entry in journal].count(queue.EVENT_STARTED) == 2
        assert [entry.event for entry in journal].count(queue.EVENT_RETRY) == 1
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("error", "status", "event", "code", "reason_part"),
    [
        (CubeTransientError("сеть"), queue.STATUS_QUEUED, queue.EVENT_RETRY, "retry", "сеть"),
        (
            CubePermanentError("навсегда"),
            queue.STATUS_FAILED,
            queue.EVENT_FAILED,
            "failed",
            "навсегда",
        ),
        (
            RuntimeError("boom"),
            queue.STATUS_QUEUED,
            queue.EVENT_RETRY,
            "retry",
            "RuntimeError: boom",
        ),
    ],
)
def test_cube_batch_exceptions_return_rows_to_queue_or_fail(
    tmp_path: Path,
    error: Exception,
    status: str,
    event: str,
    code: str,
    reason_part: str,
) -> None:
    """Transient and unexpected errors retry; permanent errors fail the batch."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variant = _variant(_step("gen"))
        _enqueue_one(connection, variant)

        def fail(_items: tuple[CubeItem, ...]) -> CubeResult:
            raise error

        cube, _ = _fake_cube(fail)
        report = run_step_pass(
            connection,
            _PROFILE,
            variant,
            variant.steps[0],
            cube,
            {},
            _context(tmp_path),
            5,
            _NOW,
        )
        assert report.claimed == 1
        assert report.code == code
        if status == queue.STATUS_QUEUED:
            assert report.retry == 1
        else:
            assert report.failed == 1
        row = _row(connection, "item-1", "gen")
        assert row is not None
        assert row.status == status
        assert row.reason is not None
        assert reason_part in row.reason
        assert row.lease_owner is None
        journal = queue.list_journal(connection, _PROFILE, step_id="gen")
        assert any(
            entry.event == event and reason_part in (entry.reason or "") for entry in journal
        )
    finally:
        connection.close()


@pytest.mark.parametrize(
    "violation",
    ["missing", "duplicate", "foreign", "reason", "type"],
)
def test_protocol_violations_are_permanent_failures(
    tmp_path: Path,
    violation: str,
) -> None:
    """Any broken CubeResult fails the claimed rows and is journaled."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variant = _variant(_step("gen"))
        _enqueue_one(connection, variant)

        def broken(items: tuple[CubeItem, ...]) -> Any:
            key = items[0].key
            if violation == "missing":
                return CubeResult(outcomes=())
            if violation == "duplicate":
                return CubeResult(
                    outcomes=(
                        CubeOutcome(key=key, status=CubeOutcomeStatus.OK),
                        CubeOutcome(key=key, status=CubeOutcomeStatus.OK),
                    )
                )
            if violation == "foreign":
                return CubeResult(
                    outcomes=(CubeOutcome(key="stranger", status=CubeOutcomeStatus.OK),)
                )
            if violation == "reason":
                bad = CubeOutcome.model_construct(
                    key=key,
                    status=CubeOutcomeStatus.FAILED,
                    outputs={},
                    reason=None,
                )
                return CubeResult.model_construct(outcomes=(bad,))
            return object()

        cube, _ = _fake_cube(broken)
        report = run_step_pass(
            connection,
            _PROFILE,
            variant,
            variant.steps[0],
            cube,
            {},
            _context(tmp_path),
            5,
            _NOW,
        )
        assert report.claimed == 1
        assert report.failed == 1
        assert report.progressed is False
        assert report.code == "failed"
        row = _row(connection, "item-1", "gen")
        assert row is not None
        assert row.status == queue.STATUS_FAILED
        assert row.reason is not None and row.reason.strip()
        assert row.lease_owner is None
        journal = queue.list_journal(connection, _PROFILE, step_id="gen")
        assert any(entry.event == queue.EVENT_FAILED and entry.reason for entry in journal)
    finally:
        connection.close()


def test_invalid_outputs_mark_item_failed_with_reason(tmp_path: Path) -> None:
    """An ok outcome whose outputs are not JSON fails only that item."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variant = _variant(_step("gen"))
        _enqueue_one(connection, variant)
        cube, _ = _fake_cube(
            lambda items: CubeResult(
                outcomes=tuple(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.OK,
                        outputs={"bad": object()},
                    )
                    for item in items
                )
            )
        )
        report = run_step_pass(
            connection,
            _PROFILE,
            variant,
            variant.steps[0],
            cube,
            {},
            _context(tmp_path),
            5,
            _NOW,
        )
        assert report.failed == 1
        assert report.code == "failed"
        row = _row(connection, "item-1", "gen")
        assert row is not None
        assert row.status == queue.STATUS_FAILED
        assert row.reason is not None and "outputs" in row.reason
    finally:
        connection.close()


def test_mixed_outcomes_report_partial_code(tmp_path: Path) -> None:
    """ok together with retry yields a partial pass and keeps both rows."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variant = _variant(_step("gen"))
        enqueue_items(
            connection,
            _PROFILE,
            [variant],
            [EnqueueItem("a", {"x": 1}), EnqueueItem("b", {"x": 2})],
            _NOW,
        )

        def handler(items: tuple[CubeItem, ...]) -> CubeResult:
            outcomes = []
            for item in items:
                if item.key == "a":
                    outcomes.append(
                        CubeOutcome(
                            key=item.key,
                            status=CubeOutcomeStatus.OK,
                            outputs={"ok": True},
                        )
                    )
                else:
                    outcomes.append(
                        CubeOutcome(
                            key=item.key,
                            status=CubeOutcomeStatus.RETRY,
                            reason="позже",
                        )
                    )
            return CubeResult(outcomes=tuple(outcomes))

        cube, _ = _fake_cube(handler)
        report = run_step_pass(
            connection,
            _PROFILE,
            variant,
            variant.steps[0],
            cube,
            {},
            _context(tmp_path),
            5,
            _NOW,
        )
        assert report.claimed == 2
        assert report.ok == 1
        assert report.retry == 1
        assert report.progressed is True
        assert report.code == "partial"
        assert _row(connection, "a", "gen").status == queue.STATUS_DONE
        assert _row(connection, "b", "gen").status == queue.STATUS_QUEUED
    finally:
        connection.close()


def test_step_markers_resolve_whole_outputs_and_named_output(tmp_path: Path) -> None:
    """$step references resolve whole outputs, a named output and nested lists."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variant = _variant(
            _step("gen"),
            _step(
                "post",
                inputs={
                    "whole": {"$step": "gen"},
                    "clip": {"$step": "gen", "output": "clip"},
                    "nested": [{"$step": "gen", "output": "clip"}],
                    "static": {"k": 2},
                },
            ),
        )
        gen_step, post_step = variant.steps
        _enqueue_one(
            connection,
            variant,
            inputs={"base": 1, "nested_base": {"a": 1}},
        )
        gen_cube, _ = _fake_cube(
            lambda items: CubeResult(
                outcomes=tuple(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.OK,
                        outputs={"clip": "a.mp4", "meta": {"n": 1, "tags": ["x"]}},
                    )
                    for item in items
                )
            )
        )
        run_step_pass(
            connection,
            _PROFILE,
            variant,
            gen_step,
            gen_cube,
            {},
            _context(tmp_path),
            5,
            _NOW,
        )
        seen: list[Mapping[str, Any]] = []

        def post_handler(items: tuple[CubeItem, ...]) -> CubeResult:
            seen.extend(item.inputs for item in items)
            return CubeResult(
                outcomes=tuple(
                    CubeOutcome(key=item.key, status=CubeOutcomeStatus.OK) for item in items
                )
            )

        post_cube, _ = _fake_cube(post_handler)
        report = run_step_pass(
            connection,
            _PROFILE,
            variant,
            post_step,
            post_cube,
            {},
            _context(tmp_path),
            5,
            _NOW,
        )
        assert report.ok == 1
        assert seen == [
            {
                "base": 1,
                "nested_base": {"a": 1},
                "whole": {"clip": "a.mp4", "meta": {"n": 1, "tags": ["x"]}},
                "clip": "a.mp4",
                "nested": ["a.mp4"],
                "static": {"k": 2},
            }
        ]
    finally:
        connection.close()


def test_missing_step_output_fails_item_permanently(tmp_path: Path) -> None:
    """A $step reference to an absent output fails the item without a cube call."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variant = _variant(
            _step("gen"),
            _step("post", inputs={"x": {"$step": "gen", "output": "missing"}}),
        )
        gen_step, post_step = variant.steps
        _enqueue_one(connection, variant)
        gen_cube, _ = _fake_cube(
            lambda items: CubeResult(
                outcomes=tuple(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.OK,
                        outputs={"clip": "a.mp4"},
                    )
                    for item in items
                )
            )
        )
        run_step_pass(
            connection,
            _PROFILE,
            variant,
            gen_step,
            gen_cube,
            {},
            _context(tmp_path),
            5,
            _NOW,
        )
        calls: list[str] = []

        def fail(_items: tuple[CubeItem, ...]) -> CubeResult:
            calls.append("called")
            raise AssertionError("cube must not be called")

        post_cube, _ = _fake_cube(fail)
        report = run_step_pass(
            connection,
            _PROFILE,
            variant,
            post_step,
            post_cube,
            {},
            _context(tmp_path),
            5,
            _NOW,
        )
        assert report.failed == 1
        assert report.code == "failed"
        assert calls == []
        row = _row(connection, "item-1", "post")
        assert row is not None
        assert row.status == queue.STATUS_FAILED
        assert row.reason is not None and "нет выхода" in row.reason
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("marker", "message"),
    [
        ({"$step": "gen"}, "нет строки"),
        ({"$step": "later"}, "более ранний"),
    ],
)
def test_step_marker_missing_prior_row_or_future_reference_fails(
    tmp_path: Path,
    marker: Mapping[str, Any],
    message: str,
) -> None:
    """A marker without its prior row or pointing to a future step is permanent."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        current = "post" if marker.get("$step") == "gen" else "gen"
        variant = _variant(_step("gen"), _step("post"))
        step = variant.steps[1] if current == "post" else variant.steps[0]
        queue.enqueue(
            connection,
            profile_id=_PROFILE,
            variant_id="main",
            item_key="item-1",
            step_id=current,
            inputs={"x": marker},
            now=_NOW,
        )
        connection.commit()
        calls: list[str] = []

        def fail(_items: tuple[CubeItem, ...]) -> CubeResult:
            calls.append("called")
            raise AssertionError("cube must not be called")

        cube, _ = _fake_cube(fail)
        report = run_step_pass(
            connection,
            _PROFILE,
            variant,
            step,
            cube,
            {},
            _context(tmp_path),
            5,
            _NOW,
        )
        assert report.failed == 1
        assert calls == []
        row = _row(connection, "item-1", current)
        assert row is not None
        assert row.status == queue.STATUS_FAILED
        assert row.reason is not None and message in row.reason
    finally:
        connection.close()


@pytest.mark.parametrize("prior_status", ["queued", "running"])
def test_dependent_step_waits_for_an_unfinished_prior_step(
    tmp_path: Path,
    prior_status: str,
) -> None:
    """A queued or running prior step keeps the dependent row queued, never failed."""
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variant = _variant(
            _step("gen"),
            _step("post", inputs={"x": {"$step": "gen", "output": "value"}}),
        )
        _enqueue_one(connection, variant)
        queue.enqueue(
            connection,
            profile_id=_PROFILE,
            variant_id="main",
            item_key="item-1",
            step_id="post",
            inputs={"x": {"$step": "gen", "output": "value"}},
            now=_NOW,
        )
        if prior_status == "running":
            queue.claim(
                connection,
                profile_id=_PROFILE,
                variant_id="main",
                step_id="gen",
                owner="other-worker",
                now=_NOW,
                limit=1,
            )
        connection.commit()
        calls: list[str] = []

        def fail(_items: tuple[CubeItem, ...]) -> CubeResult:
            calls.append("called")
            raise AssertionError("cube must not be called")

        cube, _ = _fake_cube(fail)
        report = run_step_pass(
            connection,
            _PROFILE,
            variant,
            variant.steps[1],
            cube,
            {},
            _context(tmp_path),
            5,
            _NOW,
        )

        assert report.retry == 1
        assert report.failed == 0
        assert calls == []
        row = _row(connection, "item-1", "post")
        assert row is not None
        assert row.status == queue.STATUS_QUEUED
        assert row.reason is not None
        assert "ждёт завершения" in row.reason
        assert "'gen'" in row.reason
        assert prior_status in row.reason
    finally:
        connection.close()


def test_old_owner_cannot_overwrite_after_takeover(
    tmp_path: Path,
    log_records: list[dict[str, Any]],
) -> None:
    """An expired lease is released, taken over and the stale owner's write loses."""
    db_path = tmp_path / "db" / "db.sqlite3"
    old_connection = connect(db_path)
    new_connection = connect(db_path)
    try:
        variant = _variant(_step("gen"))
        step = variant.steps[0]
        _enqueue_one(old_connection, variant)
        claimed = queue.claim(
            old_connection,
            profile_id=_PROFILE,
            variant_id="main",
            step_id="gen",
            owner="old-worker",
            now=_NOW,
            limit=1,
            lease_ttl=timedelta(minutes=1),
        )
        old_connection.commit()
        assert len(claimed) == 1
        stale_write: list[bool] = []

        def handler(items: tuple[CubeItem, ...]) -> CubeResult:
            stale_write.append(
                queue.mark_ok(
                    old_connection,
                    profile_id=_PROFILE,
                    variant_id="main",
                    item_key="item-1",
                    step_id="gen",
                    owner="old-worker",
                    now=_NOW + timedelta(minutes=2),
                    outputs={"stale": True},
                )
            )
            old_connection.rollback()
            return CubeResult(
                outcomes=tuple(
                    CubeOutcome(
                        key=item.key,
                        status=CubeOutcomeStatus.OK,
                        outputs={"fresh": True},
                    )
                    for item in items
                )
            )

        cube, _ = _fake_cube(handler)
        report = run_step_pass(
            new_connection,
            _PROFILE,
            variant,
            step,
            cube,
            {},
            _context(tmp_path),
            5,
            _NOW + timedelta(minutes=2),
        )
        assert report.claimed == 1
        assert report.released == 1
        assert report.ok == 1
        assert stale_write == [False]
        row = _row(new_connection, "item-1", "gen")
        assert row is not None
        assert row.status == queue.STATUS_DONE
        assert row.outputs == {"fresh": True}
        journal = queue.list_journal(new_connection, _PROFILE, step_id="gen")
        ok_entries = [entry for entry in journal if entry.event == queue.EVENT_OK]
        assert len(ok_entries) == 1
        assert ok_entries[0].data == {"outputs": {"fresh": True}}
        assert any("отклонён" in str(record["message"]) for record in log_records)
    finally:
        new_connection.close()
        old_connection.close()


class _FailJournalConnection:
    """Connection proxy that fails on outcome journal inserts."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    @property
    def dialect(self) -> str:
        return str(self._connection.dialect)

    def execute(self, sql: str, params: Any = ()) -> Any:
        if "INSERT INTO production_item_journal" in sql and isinstance(params, tuple):
            event = params[5] if len(params) > 5 else None
            if event in {queue.EVENT_OK, queue.EVENT_ADVANCED}:
                raise DatabaseError("journal insert failed")
        return self._connection.execute(sql, params)

    def executemany(self, sql: str, params: Any) -> Any:
        return self._connection.executemany(sql, params)

    def begin(self) -> None:
        self._connection.begin()

    def commit(self) -> None:
        self._connection.commit()

    def rollback(self) -> None:
        self._connection.rollback()

    def close(self) -> None:
        self._connection.close()

    def columns(self, table: str) -> set[str]:
        return set(self._connection.columns(table))

    def has_table(self, table: str) -> bool:
        return bool(self._connection.has_table(table))


def test_db_error_while_journaling_rolls_back_the_transition(tmp_path: Path) -> None:
    """A failed journal insert rolls back the status change of that item."""
    real = connect(tmp_path / "db" / "db.sqlite3")
    try:
        variant = _variant(_step("gen"))
        _enqueue_one(real, variant)
        failing = _FailJournalConnection(real)
        cube, _ = _fake_cube(_ok_handler())
        with pytest.raises(DatabaseError, match="journal insert failed"):
            run_step_pass(
                failing,
                _PROFILE,
                variant,
                variant.steps[0],
                cube,
                {},
                _context(tmp_path),
                5,
                _NOW,
            )
        row = _row(real, "item-1", "gen")
        assert row is not None
        assert row.status == queue.STATUS_RUNNING
        assert row.outputs == {}
        assert row.lease_owner is not None
        journal = queue.list_journal(real, _PROFILE, step_id="gen")
        assert queue.EVENT_OK not in [entry.event for entry in journal]
        assert queue.EVENT_DONE not in [entry.event for entry in journal]
    finally:
        real.close()
