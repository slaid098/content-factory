"""Supplier ticks under supplier/<id>, shared generate pass and safe work dirs."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.unit.common.profile_helpers import add_recipe_profile
from tests.unit.common.supplier_helpers import add_supplier, make_variant

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.steps import upsert_settings
from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.schemas.steps.settings import StepMode, StepSettings, TickOutcome
from content_factory.schemas.suppliers.registry import supplier_owner_id
from content_factory.services.cubes import CubeRegistry
from content_factory.services.cubes.runner import EnqueueItem, enqueue_items
from content_factory.services.cubes.state import ItemStatePort
from content_factory.services.profiles import get_profile
from content_factory.services.steps.catalog import profile_variants
from content_factory.services.steps.generate_tick import run_generate_tick
from content_factory.services.steps.supplier_tick import (
    build_supplier_cube_context,
    run_supplier_tick,
    supplier_work_dir,
)
from content_factory.services.suppliers.registry import get_supplier

_CONFIG = GeneratorConfig(target=20, refill_at=2)
_NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
_NOW_TEXT = _NOW.isoformat()
_OWNER = "supplier/feed"

_Handler = Callable[[tuple[CubeItem, ...], Mapping[str, Any], CubeContext], CubeResult]


class _FakeCube:
    """Cube recording invocations and returning a fixed outcome."""

    def __init__(self, name: str, work_type: WorkType, handler: _Handler) -> None:
        self._passport = CubePassport(name=name, work_type=work_type, description="fake")
        self._handler = handler
        self.calls: list[tuple[tuple[CubeItem, ...], CubeContext]] = []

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
        """Record the invocation and delegate the handler."""
        batch = tuple(items)
        self.calls.append((batch, context))
        return self._handler(batch, config, context)


def _ok(
    items: tuple[CubeItem, ...],
    _config: Mapping[str, Any],
    _context: CubeContext,
) -> CubeResult:
    return CubeResult(
        outcomes=tuple(
            CubeOutcome(key=item.key, status=CubeOutcomeStatus.OK, outputs={}) for item in items
        )
    )


def _retry(
    items: tuple[CubeItem, ...],
    _config: Mapping[str, Any],
    _context: CubeContext,
) -> CubeResult:
    return CubeResult(
        outcomes=tuple(
            CubeOutcome(key=item.key, status=CubeOutcomeStatus.RETRY, reason="later")
            for item in items
        )
    )


def _registry(*cubes: _FakeCube) -> CubeRegistry:
    known = {cube.passport.name: cube for cube in cubes}
    for name, work_type in (
        ("llm", WorkType.LLM),
        ("prompts", WorkType.LOCAL),
        ("stash", WorkType.LOCAL),
        ("comfy", WorkType.GENERATE),
    ):
        known.setdefault(name, _FakeCube(name, work_type, _ok))
    return CubeRegistry({name: (lambda cube=cube: cube) for name, cube in known.items()})


def _connection(data_dir: Path) -> Any:
    return connect(data_dir / DB_DIR / DB_FILENAME)


def _add_generate_profile(data_dir: Path) -> None:
    add_recipe_profile(
        data_dir,
        variants={
            "main": {
                "type": "video",
                "steps": [{"id": "gen_step", "cube": "comfy"}],
            }
        },
    )


def _add_generate_supplier(data_dir: Path) -> None:
    steps = [
        {"id": "gen_step", "cube": "comfy", "inputs": {}, "config": {}},
        {
            "id": "stash",
            "cube": "stash",
            "inputs": {},
            "config": {"supplier_id": "feed", "type": "video"},
        },
    ]
    add_supplier(data_dir, "feed", variants={"main": {"type": "video", "steps": steps}})


def _enqueue_supplier(
    data_dir: Path,
    supplier_id: str = "feed",
    *,
    variant_id: str = "main",
    item_key: str = "item-1",
) -> None:
    supplier = get_supplier(data_dir, supplier_id)
    connection = _connection(data_dir)
    try:
        enqueue_items(
            connection,
            supplier_owner_id(supplier_id),
            list(supplier.variants.values()),
            [EnqueueItem(item_key=item_key, inputs={"prompt": "hello"})],
            _NOW,
            selected_variants=[variant_id],
        )
    finally:
        connection.close()


def _enqueue_profile(
    data_dir: Path,
    profile_id: str = "dating/profile_1",
    *,
    variant_id: str = "main",
    item_key: str = "item-1",
) -> None:
    profile = get_profile(data_dir, profile_id)
    connection = _connection(data_dir)
    try:
        enqueue_items(
            connection,
            profile.id,
            profile_variants(profile),
            [EnqueueItem(item_key=item_key, inputs={})],
            _NOW,
            selected_variants=[variant_id],
        )
    finally:
        connection.close()


def _manual_settings(owner: str, step: str, *, limit: int = 5) -> StepSettings:
    return StepSettings(
        profile_id=owner,
        step=step,
        mode=StepMode.MANUAL,
        target=0,
        refill_at=0,
        limit=limit,
        max_errors=3,
        max_idle_ticks=6,
    )


def _auto_settings(owner: str, step: str, *, limit: int = 5) -> StepSettings:
    return StepSettings(
        profile_id=owner,
        step=step,
        mode=StepMode.AUTO,
        target=0,
        refill_at=0,
        limit=limit,
        max_errors=3,
        max_idle_ticks=6,
    )


def _set_auto(data_dir: Path, owner: str, step: str) -> None:
    connection = _connection(data_dir)
    try:
        upsert_settings(connection, _auto_settings(owner, step), _NOW_TEXT)
        connection.commit()
    finally:
        connection.close()


def test_supplier_tick_runs_auto_step_under_owner_and_tracks_queue(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")
    _enqueue_supplier(tmp_path)
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    connection = _connection(tmp_path)
    try:
        report = run_supplier_tick(
            connection,
            data_dir=tmp_path,
            work_type=WorkType.LLM,
            config=_CONFIG,
            scheduled=True,
            registry=_registry(cube),
            now=_NOW,
        )
    finally:
        connection.close()

    assert [(tick.profile_id, tick.step, tick.outcome) for tick in report.results] == [
        (_OWNER, "llm_step", TickOutcome.SUCCESS)
    ]
    assert len(cube.calls) == 1
    assert [item.key for item in cube.calls[0][0]] == ["item-1"]
    context = cube.calls[0][1]
    assert context.owner_id == _OWNER
    assert context.data_dir == tmp_path
    assert context.work_dir == tmp_path.resolve() / "work" / "suppliers" / "feed"
    assert report.code() == "done"


def test_supplier_tick_skips_other_work_types_and_filters(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")
    add_supplier(tmp_path, "other", variants={"main": make_variant("other")})
    _enqueue_supplier(tmp_path)
    local_cube = _FakeCube("prompts", WorkType.LOCAL, _ok)
    llm_cube = _FakeCube("llm", WorkType.LLM, _ok)
    registry = _registry(local_cube, llm_cube)
    connection = _connection(tmp_path)
    try:
        local_only = run_supplier_tick(
            connection,
            data_dir=tmp_path,
            work_type=WorkType.LOCAL,
            config=_CONFIG,
            scheduled=True,
            registry=registry,
            now=_NOW,
        )
        filtered = run_supplier_tick(
            connection,
            data_dir=tmp_path,
            work_type=WorkType.LLM,
            config=_CONFIG,
            scheduled=True,
            supplier="other",
            step="llm_step",
            registry=registry,
            now=_NOW,
        )
        missing = run_supplier_tick(
            connection,
            data_dir=tmp_path,
            work_type=WorkType.LLM,
            config=_CONFIG,
            scheduled=True,
            supplier="ghost",
            registry=registry,
            now=_NOW,
        )
        unsafe = run_supplier_tick(
            connection,
            data_dir=tmp_path,
            work_type=WorkType.LLM,
            config=_CONFIG,
            scheduled=True,
            supplier="../feed",
            registry=registry,
            now=_NOW,
        )
    finally:
        connection.close()

    assert [(tick.profile_id, tick.step, tick.outcome) for tick in local_only.results] == [
        (_OWNER, "local_step", TickOutcome.NEUTRAL),
        (_OWNER, "stash", TickOutcome.NEUTRAL),
        ("supplier/other", "local_step", TickOutcome.NEUTRAL),
        ("supplier/other", "stash", TickOutcome.NEUTRAL),
    ]
    assert [(tick.profile_id, tick.outcome) for tick in filtered.results] == [
        ("supplier/other", TickOutcome.NEUTRAL)
    ]
    assert llm_cube.calls == []
    assert missing.results == ()
    assert unsafe.results == ()


def test_scheduled_supplier_tick_skips_manual_and_records_guard(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")
    _enqueue_supplier(tmp_path)
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    connection = _connection(tmp_path)
    try:
        upsert_settings(connection, _manual_settings(_OWNER, "llm_step"), _NOW_TEXT)
        connection.commit()
        report = run_supplier_tick(
            connection,
            data_dir=tmp_path,
            work_type=WorkType.LLM,
            config=_CONFIG,
            scheduled=True,
            registry=_registry(cube),
            now=_NOW,
        )
    finally:
        connection.close()

    assert [(tick.profile_id, tick.outcome, tick.reason) for tick in report.results] == [
        (_OWNER, TickOutcome.SKIPPED, "режим manual")
    ]
    assert cube.calls == []


def test_manual_supplier_tick_executes_in_manual_without_touching_state(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")
    _enqueue_supplier(tmp_path)
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    connection = _connection(tmp_path)
    try:
        upsert_settings(connection, _manual_settings(_OWNER, "llm_step"), _NOW_TEXT)
        connection.commit()
        before = connection.execute(
            'SELECT mode, target, refill_at, "limit" FROM step_settings WHERE profile_id = ?',
            (_OWNER,),
        ).fetchone()
        report = run_supplier_tick(
            connection,
            data_dir=tmp_path,
            work_type=WorkType.LLM,
            config=_CONFIG,
            scheduled=False,
            supplier="feed",
            step="llm_step",
            registry=_registry(cube),
            now=_NOW,
        )
        after = connection.execute(
            'SELECT mode, target, refill_at, "limit" FROM step_settings WHERE profile_id = ?',
            (_OWNER,),
        ).fetchone()
        state_rows = connection.execute(
            "SELECT COUNT(*) FROM step_state WHERE profile_id = ?",
            (_OWNER,),
        ).fetchone()
    finally:
        connection.close()

    assert [(tick.outcome, tick.scheduled) for tick in report.results] == [
        (TickOutcome.SUCCESS, False)
    ]
    assert len(cube.calls) == 1
    assert before is not None and after is not None
    assert tuple(before) == tuple(after)
    assert state_rows is not None and state_rows[0] == 0


def test_supplier_tick_context_failure_is_failed_and_records_guard(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")
    _enqueue_supplier(tmp_path)

    def failing_factory(_supplier: Any) -> CubeContext:
        raise SupplierError("небезопасный рабочий каталог")

    connection = _connection(tmp_path)
    try:
        report = run_supplier_tick(
            connection,
            data_dir=tmp_path,
            work_type=WorkType.LLM,
            config=_CONFIG,
            scheduled=True,
            registry=_registry(),
            now=_NOW,
            context_factory=failing_factory,
        )
    finally:
        connection.close()

    assert len(report.results) == 1
    tick = report.results[0]
    assert tick.profile_id == _OWNER
    assert tick.outcome is TickOutcome.FAILED
    assert tick.reason is not None and "контекст" in tick.reason


def test_supplier_tick_retry_stays_idle_with_reason(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")
    _enqueue_supplier(tmp_path)
    cube = _FakeCube("llm", WorkType.LLM, _retry)
    connection = _connection(tmp_path)
    try:
        report = run_supplier_tick(
            connection,
            data_dir=tmp_path,
            work_type=WorkType.LLM,
            config=_CONFIG,
            scheduled=True,
            registry=_registry(cube),
            now=_NOW,
        )
    finally:
        connection.close()

    assert report.results[0].outcome is TickOutcome.IDLE
    assert report.results[0].reason is not None
    assert "повторов" in report.results[0].reason


def test_supplier_work_dir_is_safe_and_rejects_symlink_or_file(tmp_path: Path) -> None:
    path = supplier_work_dir(tmp_path, "feed")

    assert path == tmp_path.resolve() / "work" / "suppliers" / "feed"
    assert path.is_dir()

    with pytest.raises(SupplierError):
        supplier_work_dir(tmp_path, "../feed")

    linked_work = tmp_path / "linked-work"
    linked_work.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (linked_work / "work").symlink_to(outside, target_is_directory=True)
    with pytest.raises(SupplierError, match="symlink"):
        supplier_work_dir(linked_work, "feed")

    file_work = tmp_path / "file-work"
    file_work.mkdir()
    (file_work / "work").write_text("x", encoding="utf-8")
    with pytest.raises(SupplierError):
        supplier_work_dir(file_work, "feed")

    linked_supplier = tmp_path / "linked-supplier"
    (linked_supplier / "work" / "suppliers").mkdir(parents=True)
    (linked_supplier / "work" / "suppliers" / "feed").symlink_to(
        outside,
        target_is_directory=True,
    )
    with pytest.raises(SupplierError, match="symlink"):
        supplier_work_dir(linked_supplier, "feed")


def test_build_supplier_cube_context_uses_safe_work_dir_and_state(tmp_path: Path) -> None:
    add_supplier(tmp_path, "feed")
    supplier = get_supplier(tmp_path, "feed")

    context = build_supplier_cube_context(tmp_path, supplier)

    assert context.data_dir == tmp_path
    assert context.work_dir == tmp_path.resolve() / "work" / "suppliers" / "feed"
    assert isinstance(context.state, ItemStatePort)
    assert context.servers is None


def test_run_generate_tick_supplier_only_skips_profiles_and_passes_shared_context(
    tmp_path: Path,
) -> None:
    _add_generate_profile(tmp_path)
    _add_generate_supplier(tmp_path)
    _enqueue_profile(tmp_path)
    _enqueue_supplier(tmp_path)
    _set_auto(tmp_path, _OWNER, "gen_step")
    profile_cube = _FakeCube("comfy", WorkType.GENERATE, _ok)
    supplier_cube = _FakeCube("comfy", WorkType.GENERATE, _ok)
    # One registry serves both passes; route each owner to its own recorder.
    route: dict[str, _FakeCube] = {}

    def dispatch(
        items: tuple[CubeItem, ...],
        config: Mapping[str, Any],
        context: CubeContext,
    ) -> CubeResult:
        target = route[context.owner_id]
        target.calls.append((items, context))
        return _ok(items, config, context)

    shared = _FakeCube("comfy", WorkType.GENERATE, dispatch)
    route["dating/profile_1"] = profile_cube
    route[_OWNER] = supplier_cube
    registry = _registry(shared)
    tracker = _RecordingTracker()
    port = ItemStatePort()
    connection = _connection(tmp_path)
    try:
        report = run_generate_tick(
            connection,
            data_dir=tmp_path,
            config=_CONFIG,
            scheduled=True,
            supplier="feed",
            registry=registry,
            now=_NOW,
            tracker=tracker,
            state_port=port,
        )
    finally:
        connection.close()

    assert [(tick.profile_id, tick.outcome) for tick in report.results] == [
        (_OWNER, TickOutcome.SUCCESS)
    ]
    assert len(supplier_cube.calls) == 1
    assert profile_cube.calls == []
    context = supplier_cube.calls[0][1]
    assert context.servers is tracker
    assert context.state is port
    assert tracker.destroyed == 1


class _RecordingTracker:
    """Minimal stand-in for PassServerTracker used by run_generate_tick tests."""

    def __init__(self) -> None:
        self.destroyed = 0

    def run_id(self) -> str:
        """Return the worker run id."""
        return "test-run"

    def provider_for(self, _contract_id: str) -> Any:
        """Return no provider."""
        return None

    def journal_for(self, _contract_id: str) -> Any:
        """Return no journal."""
        return None

    def _configure(self, *, provider: Any = None, journal: Any = None) -> None:
        """Accept pass-level defaults without storing them."""

    def set_candidate(self, *_args: Any, **_kwargs: Any) -> None:
        """Accept no adoption candidates."""

    def track_teardown(self, *_args: Any, **_kwargs: Any) -> None:
        """Accept no teardown work."""

    def destroy_all(self) -> None:
        """Count teardown calls."""
        self.destroyed += 1


def test_run_generate_tick_profile_only_skips_suppliers(tmp_path: Path) -> None:
    _add_generate_profile(tmp_path)
    _add_generate_supplier(tmp_path)
    _enqueue_profile(tmp_path)
    _enqueue_supplier(tmp_path)
    _set_auto(tmp_path, "dating/profile_1", "gen_step")
    calls: list[str] = []

    def handler(
        items: tuple[CubeItem, ...],
        config: Mapping[str, Any],
        context: CubeContext,
    ) -> CubeResult:
        calls.append(context.owner_id)
        return _ok(items, config, context)

    shared = _FakeCube("comfy", WorkType.GENERATE, handler)
    tracker = _RecordingTracker()
    connection = _connection(tmp_path)
    try:
        report = run_generate_tick(
            connection,
            data_dir=tmp_path,
            config=_CONFIG,
            scheduled=True,
            profile="dating/profile_1",
            registry=_registry(shared),
            now=_NOW,
            tracker=tracker,
            state_port=ItemStatePort(),
        )
    finally:
        connection.close()

    assert calls == ["dating/profile_1"]
    assert [tick.profile_id for tick in report.results] == ["dating/profile_1"]
    assert tracker.destroyed == 1


def test_run_generate_tick_without_filters_runs_profiles_and_suppliers(tmp_path: Path) -> None:
    _add_generate_profile(tmp_path)
    _add_generate_supplier(tmp_path)
    _enqueue_profile(tmp_path)
    _enqueue_supplier(tmp_path)
    _set_auto(tmp_path, "dating/profile_1", "gen_step")
    _set_auto(tmp_path, _OWNER, "gen_step")
    calls: list[str] = []

    def handler(
        items: tuple[CubeItem, ...],
        config: Mapping[str, Any],
        context: CubeContext,
    ) -> CubeResult:
        calls.append(context.owner_id)
        return _ok(items, config, context)

    shared = _FakeCube("comfy", WorkType.GENERATE, handler)
    connection = _connection(tmp_path)
    try:
        report = run_generate_tick(
            connection,
            data_dir=tmp_path,
            config=_CONFIG,
            scheduled=True,
            registry=_registry(shared),
            now=_NOW,
            tracker=_RecordingTracker(),
            state_port=ItemStatePort(),
        )
    finally:
        connection.close()

    assert calls == ["dating/profile_1", _OWNER]
    assert [tick.profile_id for tick in report.results] == ["dating/profile_1", _OWNER]


def test_run_generate_tick_rejects_profile_and_supplier_together(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        with pytest.raises(ValueError, match="взаимоисключ"):
            run_generate_tick(
                connection,
                data_dir=tmp_path,
                config=_CONFIG,
                scheduled=True,
                profile="dating/profile_1",
                supplier="feed",
                now=_NOW,
            )
    finally:
        connection.close()
