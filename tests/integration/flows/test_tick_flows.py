"""LLM and local recipe tick flows: modes, guard, filters and resilience."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.unit.common.profile_helpers import add_recipe_profile
from tests.unit.common.supplier_helpers import add_supplier

from content_factory.config.settings import get_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import production_items as queue
from content_factory.db.connection import connect
from content_factory.db.item_queries import list_items
from content_factory.db.steps import (
    get_settings as read_step_settings,
)
from content_factory.db.steps import get_state, upsert_settings, upsert_state
from content_factory.exceptions.cubes import CubePermanentError
from content_factory.flows.generate_tick import flow as generate_module
from content_factory.flows.llm_tick import flow as llm_module
from content_factory.flows.local_tick import flow as local_module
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
from content_factory.schemas.steps.settings import (
    EMPTY_STATE,
    StepMode,
    StepSettings,
    StepState,
)
from content_factory.services.cubes import CubeRegistry
from content_factory.services.cubes.runner import EnqueueItem, enqueue_items
from content_factory.services.profiles import get_profile
from content_factory.services.steps import recipe_tick as recipe_tick_module
from content_factory.services.steps import service as step_service
from content_factory.services.steps.catalog import profile_variants
from content_factory.services.suppliers.registry import get_supplier

_CONFIG = GeneratorConfig(target=20, refill_at=2)
_NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
_NOW_TEXT = _NOW.isoformat()

_Handler = Callable[[tuple[CubeItem, ...], Mapping[str, Any], CubeContext], CubeResult]


class _FakeCube:
    """Cube recording every batch and delegating its result to a handler."""

    def __init__(
        self,
        name: str,
        work_type: WorkType,
        handler: _Handler,
    ) -> None:
        self._passport = CubePassport(name=name, work_type=work_type, description="fake")
        self._handler = handler
        self.calls: list[tuple[tuple[CubeItem, ...], Mapping[str, Any], CubeContext]] = []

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
        """Record the invocation and delegate the result."""
        batch = tuple(items)
        self.calls.append((batch, dict(config), context))
        return self._handler(batch, config, context)


def _ok(
    items: tuple[CubeItem, ...],
    _config: Mapping[str, Any],
    _context: CubeContext,
) -> CubeResult:
    return CubeResult(
        outcomes=tuple(
            CubeOutcome(key=item.key, status=CubeOutcomeStatus.OK, outputs={"ok": True})
            for item in items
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


def _permanent_failure(
    _items: tuple[CubeItem, ...],
    _config: Mapping[str, Any],
    _context: CubeContext,
) -> CubeResult:
    raise CubePermanentError("bad batch")


def _registry(*cubes: _FakeCube) -> CubeRegistry:
    known = {cube.passport.name: cube for cube in cubes}
    if "prompts" not in known:
        known["prompts"] = _FakeCube("prompts", WorkType.LOCAL, _ok)
    if "stash" not in known:
        known["stash"] = _FakeCube("stash", WorkType.LOCAL, _ok)
    return CubeRegistry({name: (lambda cube=cube: cube) for name, cube in known.items()})


@pytest.fixture(autouse=True)
def _flow_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Point flows at an isolated data directory and silence Telegram."""
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    monkeypatch.setattr(
        step_service,
        "_send_trip_alert",
        lambda _connection, _text, now: now,
    )
    monkeypatch.setattr(step_service, "save_alert_time", lambda *_args, **_kwargs: None)
    yield
    get_settings.cache_clear()


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """Return the isolated data directory of the test."""
    return tmp_path


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, datetime]]:
    """Record critical alerts instead of sending them."""
    sent: list[tuple[str, datetime]] = []

    def _send(_connection: Any, text: str, now: datetime) -> datetime:
        sent.append((text, now))
        return now

    monkeypatch.setattr(step_service, "_send_trip_alert", _send)
    return sent


def _connection(data_dir: Path) -> Any:
    return connect(data_dir / DB_DIR / DB_FILENAME)


def _enqueue(data_dir: Path, profile_id: str, item_key: str = "item-1") -> None:
    profile = get_profile(data_dir, profile_id)
    variants = profile_variants(profile)
    connection = _connection(data_dir)
    try:
        enqueue_items(
            connection,
            profile_id,
            variants,
            [EnqueueItem(item_key=item_key, inputs={"prompt": "hello"})],
            _NOW,
        )
    finally:
        connection.close()


def _settings(step: str, *, mode: StepMode = StepMode.AUTO, **overrides: Any) -> StepSettings:
    values: dict[str, Any] = {
        "profile_id": "dating/profile_1",
        "step": step,
        "mode": mode,
        "target": 0,
        "refill_at": 0,
        "limit": 5,
        "max_errors": 3,
        "max_idle_ticks": 6,
    }
    values.update(overrides)
    return StepSettings(**values)


def _persist_settings(data_dir: Path, settings: StepSettings) -> None:
    connection = _connection(data_dir)
    try:
        upsert_settings(connection, settings, _NOW_TEXT)
        connection.commit()
    finally:
        connection.close()


def _persist_state(data_dir: Path, step: str, state: StepState) -> None:
    connection = _connection(data_dir)
    try:
        upsert_state(connection, "dating/profile_1", step, state, _NOW_TEXT)
        connection.commit()
    finally:
        connection.close()


def _read_settings(data_dir: Path, step: str) -> StepSettings:
    connection = _connection(data_dir)
    try:
        return read_step_settings(
            connection,
            "dating/profile_1",
            step,
            _CONFIG,
            WorkType.LLM,
        )
    finally:
        connection.close()


def _read_state(data_dir: Path, step: str) -> StepState:
    connection = _connection(data_dir)
    try:
        return get_state(connection, "dating/profile_1", step)
    finally:
        connection.close()


def _items(data_dir: Path, status: str | None = None) -> list[queue.ProductionItem]:
    connection = _connection(data_dir)
    try:
        return list_items(connection, "dating/profile_1", status=status)
    finally:
        connection.close()


def test_llm_tick_scheduled_auto_runs_cube_and_records_guard(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    _enqueue(data_dir, "dating/profile_1")
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(
        scheduled_tick=True,
        profile="dating/profile_1",
        step="llm_step",
    )

    assert code == "done"
    assert len(cube.calls) == 1
    batch, config, context = cube.calls[0]
    assert [item.key for item in batch] == ["item-1"]
    assert config == {}
    assert context.data_dir == data_dir
    assert context.work_dir == data_dir / "work" / "dating" / "profile_1"
    assert context.work_dir.is_dir()
    assert len(_items(data_dir, "done")) == 1
    state = _read_state(data_dir, "llm_step")
    assert state.last_success_at == state.last_tick_at
    assert state.error_streak == 0
    assert state.idle_ticks == 0
    stored = _read_settings(data_dir, "llm_step")
    assert stored.mode is StepMode.AUTO
    assert stored.limit == 5


def test_local_tick_serves_only_local_steps(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(
        data_dir,
        variants={
            "main": {
                "type": "video",
                "steps": [
                    {"id": "local_step", "cube": "prompts"},
                    {"id": "llm_step", "cube": "llm"},
                ],
            }
        },
    )
    _enqueue(data_dir, "dating/profile_1")
    local_cube = _FakeCube("prompts", WorkType.LOCAL, _ok)
    llm_cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(
        local_module,
        "default_registry",
        lambda: _registry(local_cube, llm_cube),
    )

    code = local_module.local_tick.fn(
        scheduled_tick=True,
        profile="dating/profile_1",
        step="local_step",
    )

    assert code == "done"
    assert len(local_cube.calls) == 1
    assert llm_cube.calls == []
    assert _read_state(data_dir, "llm_step") == EMPTY_STATE


def test_scheduled_tick_skips_a_manual_recipe_step(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    alerts: list[tuple[str, datetime]],
) -> None:
    add_recipe_profile(data_dir)
    _enqueue(data_dir, "dating/profile_1")
    manual = _settings("llm_step", mode=StepMode.MANUAL)
    _persist_settings(data_dir, manual)
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(
        scheduled_tick=True,
        profile="dating/profile_1",
        step="llm_step",
    )

    assert code == "idle"
    assert cube.calls == []
    assert len(_items(data_dir, "queued")) == 1
    state = _read_state(data_dir, "llm_step")
    assert state.last_tick_at is not None
    assert state.idle_ticks == 0
    assert state.error_streak == 0
    assert _read_settings(data_dir, "llm_step") == manual
    assert alerts == []


@pytest.mark.parametrize("mode", [StepMode.MANUAL, StepMode.AUTO])
def test_manual_pass_runs_without_mutating_settings_or_state(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    alerts: list[tuple[str, datetime]],
    mode: StepMode,
) -> None:
    add_recipe_profile(data_dir)
    _enqueue(data_dir, "dating/profile_1")
    settings = _settings("llm_step", mode=mode, limit=2)
    _persist_settings(data_dir, settings)
    state = StepState(2, 4, "2026-11-23T10:00:00+00:00", None, None, _NOW_TEXT, "old")
    _persist_state(data_dir, "llm_step", state)
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(profile="dating/profile_1", step="llm_step")

    assert code == "done"
    assert len(cube.calls) == 1
    assert len(_items(data_dir, "done")) == 1
    assert _read_settings(data_dir, "llm_step") == settings
    assert _read_state(data_dir, "llm_step") == state
    assert alerts == []


def test_manual_pass_without_filters_runs_all_work_type_steps_without_guard(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    alerts: list[tuple[str, datetime]],
) -> None:
    add_recipe_profile(
        data_dir,
        variants={
            "main": {
                "type": "video",
                "steps": [{"id": "llm_one", "cube": "llm"}],
            },
            "alt": {
                "type": "video",
                "steps": [{"id": "llm_two", "cube": "llm"}],
            },
        },
    )
    _enqueue(data_dir, "dating/profile_1")
    one = _settings("llm_one", mode=StepMode.MANUAL)
    two = _settings("llm_two", mode=StepMode.MANUAL)
    _persist_settings(data_dir, one)
    _persist_settings(data_dir, two)
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(scheduled_tick=False)

    assert code == "done"
    assert len(cube.calls) == 2
    assert len(_items(data_dir, "done")) == 2
    assert _read_settings(data_dir, "llm_one") == one
    assert _read_settings(data_dir, "llm_two") == two
    assert _read_state(data_dir, "llm_one") == EMPTY_STATE
    assert _read_state(data_dir, "llm_two") == EMPTY_STATE
    assert alerts == []


def test_tick_limit_is_shared_across_variants_of_one_step(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(
        data_dir,
        variants={
            "main": {
                "type": "video",
                "steps": [{"id": "shared", "cube": "llm"}],
            },
            "alt": {
                "type": "video",
                "steps": [{"id": "shared", "cube": "llm"}],
            },
        },
    )
    _enqueue(data_dir, "dating/profile_1")
    _persist_settings(data_dir, _settings("shared", limit=1))
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(
        scheduled_tick=True,
        profile="dating/profile_1",
        step="shared",
    )

    assert code == "done"
    assert len(cube.calls) == 1
    assert len(cube.calls[0][0]) == 1
    assert len(_items(data_dir, "done")) == 1
    assert len(_items(data_dir, "queued")) == 1


def test_idle_trips_guard_and_sends_alert_after_the_limit(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    alerts: list[tuple[str, datetime]],
    log_records: list[dict[str, Any]],
) -> None:
    add_recipe_profile(data_dir)
    _enqueue(data_dir, "dating/profile_1")
    _persist_settings(
        data_dir,
        _settings("llm_step", limit=1, max_idle_ticks=2),
    )
    cube = _FakeCube("llm", WorkType.LLM, _retry)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    first = llm_module.llm_tick.fn(
        scheduled_tick=True,
        profile="dating/profile_1",
        step="llm_step",
    )
    assert first == "retry"
    assert _read_settings(data_dir, "llm_step").mode is StepMode.AUTO
    assert _read_state(data_dir, "llm_step").idle_ticks == 1
    assert alerts == []
    assert any(
        record["level"].name == "WARNING" and "llm_step" in record["message"]
        for record in log_records
    )

    second = llm_module.llm_tick.fn(
        scheduled_tick=True,
        profile="dating/profile_1",
        step="llm_step",
    )

    assert second == "retry"
    assert _read_settings(data_dir, "llm_step").mode is StepMode.MANUAL
    state = _read_state(data_dir, "llm_step")
    assert state.idle_ticks == 2
    assert state.tripped_at is not None
    assert state.trip_reason is not None
    assert len(alerts) == 1
    assert "llm_step" in alerts[0][0]


def test_permanent_cube_failure_maps_to_failed_and_trips_errors(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    alerts: list[tuple[str, datetime]],
) -> None:
    add_recipe_profile(data_dir)
    _enqueue(data_dir, "dating/profile_1")
    _persist_settings(
        data_dir,
        _settings("llm_step", limit=1, max_errors=1),
    )
    cube = _FakeCube("llm", WorkType.LLM, _permanent_failure)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(
        scheduled_tick=True,
        profile="dating/profile_1",
        step="llm_step",
    )

    assert code == "failed"
    assert len(_items(data_dir, "failed")) == 1
    state = _read_state(data_dir, "llm_step")
    assert state.error_streak == 1
    assert state.tripped_at is not None
    assert _read_settings(data_dir, "llm_step").mode is StepMode.MANUAL
    assert len(alerts) == 1


def test_running_lease_returns_idle_with_reason_without_cancelling_work(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    alerts: list[tuple[str, datetime]],
    log_records: list[dict[str, Any]],
) -> None:
    add_recipe_profile(data_dir)
    _enqueue(data_dir, "dating/profile_1")
    _persist_settings(
        data_dir,
        _settings("llm_step", limit=1, max_idle_ticks=1),
    )
    connection = _connection(data_dir)
    try:
        variants = profile_variants(get_profile(data_dir, "dating/profile_1"))
        claimed = queue.claim(
            connection,
            profile_id="dating/profile_1",
            owner="other-worker",
            now=datetime.now(UTC),
            limit=1,
            variant_id=variants[0].id,
            step_id="llm_step",
        )
        connection.commit()
    finally:
        connection.close()
    assert len(claimed) == 1
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(
        scheduled_tick=True,
        profile="dating/profile_1",
        step="llm_step",
    )

    assert code == "idle"
    assert cube.calls == []
    running = _items(data_dir, "running")
    assert len(running) == 1
    assert running[0].lease_owner == "other-worker"
    state = _read_state(data_dir, "llm_step")
    assert state.idle_ticks == 1
    assert state.tripped_at is not None
    assert len(alerts) == 1
    assert any(
        record["level"].name == "WARNING" and "очередь не пуста" in record["message"]
        for record in log_records
    )


def test_guard_write_error_does_not_crash_the_tick(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    _enqueue(data_dir, "dating/profile_1")
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    def broken_record(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("guard database down")

    monkeypatch.setattr(recipe_tick_module, "record_tick", broken_record)

    code = llm_module.llm_tick.fn(
        scheduled_tick=True,
        profile="dating/profile_1",
        step="llm_step",
    )

    assert code == "done"
    assert len(_items(data_dir, "done")) == 1
    assert _read_state(data_dir, "llm_step") == EMPTY_STATE


def test_alert_error_does_not_crash_the_tick(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    _enqueue(data_dir, "dating/profile_1")
    _persist_settings(
        data_dir,
        _settings("llm_step", limit=1, max_idle_ticks=1),
    )
    cube = _FakeCube("llm", WorkType.LLM, _retry)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    def failing_alert(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("telegram down")

    monkeypatch.setattr(step_service, "_send_trip_alert", failing_alert)

    code = llm_module.llm_tick.fn(
        scheduled_tick=True,
        profile="dating/profile_1",
        step="llm_step",
    )

    assert code == "retry"
    assert _read_settings(data_dir, "llm_step").mode is StepMode.MANUAL
    assert _read_state(data_dir, "llm_step").tripped_at is not None


def test_broken_profile_and_unknown_filters_are_logged_and_skipped(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    add_recipe_profile(data_dir, name="profile_1")
    add_recipe_profile(data_dir, name="profile_2")
    (data_dir / "profiles" / "dating" / "profile_2" / "profile.yaml").write_text(
        "recipe: broken\n",
        encoding="utf-8",
    )
    _enqueue(data_dir, "dating/profile_1")
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(scheduled_tick=False)

    assert code == "done"
    assert len(cube.calls) == 1
    assert any(
        record["level"].name == "WARNING" and "dating/profile_2" in record["message"]
        for record in log_records
    )

    missing_profile = llm_module.llm_tick.fn(
        scheduled_tick=False,
        profile="dating/missing",
        step="llm_step",
    )
    missing_step = llm_module.llm_tick.fn(
        scheduled_tick=False,
        profile="dating/profile_1",
        step="missing_step",
    )
    unsafe = llm_module.llm_tick.fn(
        scheduled_tick=False,
        profile="../escape",
        step="bad/id",
    )

    assert missing_profile == missing_step == unsafe == "idle"
    assert len(cube.calls) == 1
    assert any(
        record["level"].name == "WARNING" and "dating/missing" in record["message"]
        for record in log_records
    )
    assert any(
        record["level"].name == "WARNING" and "missing_step" in record["message"]
        for record in log_records
    )


def _reject(
    items: tuple[CubeItem, ...],
    _config: Mapping[str, Any],
    _context: CubeContext,
) -> CubeResult:
    return CubeResult(
        outcomes=tuple(
            CubeOutcome(
                key=item.key,
                status=CubeOutcomeStatus.REJECTED,
                reason="bad content",
            )
            for item in items
        )
    )


def test_empty_queue_records_a_neutral_tick_without_calling_the_cube(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    alerts: list[tuple[str, datetime]],
) -> None:
    add_recipe_profile(data_dir)
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(
        scheduled_tick=True,
        profile="dating/profile_1",
        step="llm_step",
    )

    assert code == "idle"
    assert cube.calls == []
    state = _read_state(data_dir, "llm_step")
    assert state.last_tick_at is not None
    assert state.idle_ticks == 0
    assert state.error_streak == 0
    assert alerts == []


def test_limit_zero_claims_nothing_and_logs_a_non_silent_idle(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    alerts: list[tuple[str, datetime]],
    log_records: list[dict[str, Any]],
) -> None:
    add_recipe_profile(data_dir)
    _enqueue(data_dir, "dating/profile_1")
    _persist_settings(data_dir, _settings("llm_step", limit=0))
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(
        scheduled_tick=True,
        profile="dating/profile_1",
        step="llm_step",
    )

    assert code == "idle"
    assert cube.calls == []
    assert len(_items(data_dir, "queued")) == 1
    state = _read_state(data_dir, "llm_step")
    assert state.idle_ticks == 1
    assert state.last_tick_at is not None
    assert alerts == []
    assert any(
        record["level"].name == "WARNING" and "очередь не пуста" in record["message"]
        for record in log_records
    )


def test_expired_lease_is_released_and_claimed_by_the_auto_tick(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    _enqueue(data_dir, "dating/profile_1")
    connection = _connection(data_dir)
    try:
        variants = profile_variants(get_profile(data_dir, "dating/profile_1"))
        claimed = queue.claim(
            connection,
            profile_id="dating/profile_1",
            owner="dead-worker",
            now=_NOW,
            limit=1,
            variant_id=variants[0].id,
            step_id="llm_step",
        )
        connection.commit()
    finally:
        connection.close()
    assert len(claimed) == 1
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(
        scheduled_tick=True,
        profile="dating/profile_1",
        step="llm_step",
    )

    assert code == "done"
    assert len(cube.calls) == 1
    assert len(_items(data_dir, "done")) == 1
    assert _items(data_dir, "running") == []
    state = _read_state(data_dir, "llm_step")
    assert state.last_success_at == state.last_tick_at
    assert state.error_streak == 0


def test_rejected_cube_outcome_maps_to_progress(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    _enqueue(data_dir, "dating/profile_1")
    cube = _FakeCube("llm", WorkType.LLM, _reject)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(
        scheduled_tick=True,
        profile="dating/profile_1",
        step="llm_step",
    )

    assert code == "partial"
    state = _read_state(data_dir, "llm_step")
    assert state.last_progress_at == state.last_tick_at
    assert state.last_success_at is None
    assert state.error_streak == 0
    assert state.idle_ticks == 0


def test_tick_without_scheduled_flag_runs_outside_prefect_without_guard(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    alerts: list[tuple[str, datetime]],
) -> None:
    add_recipe_profile(data_dir)
    _enqueue(data_dir, "dating/profile_1")
    manual = _settings("llm_step", mode=StepMode.MANUAL)
    _persist_settings(data_dir, manual)
    state = StepState(2, 5, "2026-11-23T10:00:00+00:00", None, None, None, None)
    _persist_state(data_dir, "llm_step", state)
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(profile="dating/profile_1", step="llm_step")

    assert code == "done"
    assert len(cube.calls) == 1
    assert _read_settings(data_dir, "llm_step") == manual
    assert _read_state(data_dir, "llm_step") == state
    assert alerts == []


def test_manual_pass_does_not_cancel_or_touch_a_running_lease(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    alerts: list[tuple[str, datetime]],
) -> None:
    add_recipe_profile(data_dir)
    _enqueue(data_dir, "dating/profile_1", "item-1")
    _enqueue(data_dir, "dating/profile_1", "item-2")
    manual = _settings("llm_step", mode=StepMode.MANUAL, limit=5)
    _persist_settings(data_dir, manual)
    state = StepState(1, 2, "2026-11-23T10:00:00+00:00", None, None, None, None)
    _persist_state(data_dir, "llm_step", state)
    connection = _connection(data_dir)
    try:
        variants = profile_variants(get_profile(data_dir, "dating/profile_1"))
        claimed = queue.claim(
            connection,
            profile_id="dating/profile_1",
            owner="other-worker",
            now=datetime.now(UTC),
            limit=1,
            variant_id=variants[0].id,
            step_id="llm_step",
        )
        connection.commit()
    finally:
        connection.close()
    assert len(claimed) == 1
    running_key = claimed[0].item_key
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(profile="dating/profile_1", step="llm_step")

    assert code == "done"
    assert len(cube.calls) == 1
    assert [item.key for item in cube.calls[0][0]] != [running_key]
    running = _items(data_dir, "running")
    assert len(running) == 1
    assert running[0].item_key == running_key
    assert running[0].lease_owner == "other-worker"
    assert len(_items(data_dir, "done")) == 1
    assert _read_settings(data_dir, "llm_step") == manual
    assert _read_state(data_dir, "llm_step") == state
    assert alerts == []


# ---------------------------------------------------------------------------
# Supplier ticks


_SUPPLIER_OWNER = "supplier/feed"


def _supplier_settings(
    step: str,
    *,
    mode: StepMode = StepMode.MANUAL,
    **overrides: Any,
) -> StepSettings:
    values: dict[str, Any] = {
        "profile_id": _SUPPLIER_OWNER,
        "step": step,
        "mode": mode,
        "target": 0,
        "refill_at": 0,
        "limit": 5,
        "max_errors": 3,
        "max_idle_ticks": 6,
    }
    values.update(overrides)
    return StepSettings(**values)


def _persist_supplier_settings(data_dir: Path, settings: StepSettings) -> None:
    connection = _connection(data_dir)
    try:
        upsert_settings(connection, settings, _NOW_TEXT)
        connection.commit()
    finally:
        connection.close()


def _read_supplier_settings(data_dir: Path, step: str) -> StepSettings:
    connection = _connection(data_dir)
    try:
        return read_step_settings(connection, _SUPPLIER_OWNER, step, _CONFIG, WorkType.LLM)
    finally:
        connection.close()


def _enqueue_supplier(
    data_dir: Path,
    item_key: str = "item-1",
    *,
    variant_id: str = "main",
) -> None:
    supplier = get_supplier(data_dir, "feed")
    connection = _connection(data_dir)
    try:
        enqueue_items(
            connection,
            _SUPPLIER_OWNER,
            list(supplier.variants.values()),
            [EnqueueItem(item_key=item_key, inputs={})],
            _NOW,
            selected_variants=[variant_id],
        )
    finally:
        connection.close()


def _supplier_items(data_dir: Path, status: str | None = None) -> list[queue.ProductionItem]:
    connection = _connection(data_dir)
    try:
        return list_items(connection, _SUPPLIER_OWNER, status=status)
    finally:
        connection.close()


def test_llm_tick_runs_profile_and_supplier_steps_with_same_registry(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    add_supplier(data_dir, "feed")
    _enqueue(data_dir, "dating/profile_1")
    _enqueue_supplier(data_dir)
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(scheduled_tick=True)

    assert code == "done"
    assert {context.owner_id for _batch, _config, context in cube.calls} == {
        "dating/profile_1",
        _SUPPLIER_OWNER,
    }
    assert len(_items(data_dir, "done")) == 1
    assert len(_supplier_items(data_dir, "done")) == 1
    supplier_context = next(
        context for _batch, _config, context in cube.calls if context.owner_id == _SUPPLIER_OWNER
    )
    assert supplier_context.work_dir == data_dir.resolve() / "work" / "suppliers" / "feed"
    assert _read_state(data_dir, "llm_step").last_success_at is not None
    connection = _connection(data_dir)
    try:
        supplier_state = get_state(connection, _SUPPLIER_OWNER, "llm_step")
    finally:
        connection.close()
    assert supplier_state.last_success_at is not None


def test_llm_tick_supplier_filter_skips_profiles(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_recipe_profile(data_dir)
    add_supplier(data_dir, "feed")
    _enqueue(data_dir, "dating/profile_1")
    _enqueue_supplier(data_dir)
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(
        scheduled_tick=True,
        supplier="feed",
        step="llm_step",
    )

    assert code == "done"
    assert [context.owner_id for _batch, _config, context in cube.calls] == [_SUPPLIER_OWNER]
    assert len(_items(data_dir, "queued")) == 1
    assert _read_state(data_dir, "llm_step") == EMPTY_STATE
    assert len(_supplier_items(data_dir, "done")) == 1


def test_scheduled_tick_skips_manual_supplier_step(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    alerts: list[tuple[str, datetime]],
) -> None:
    add_supplier(data_dir, "feed")
    _enqueue_supplier(data_dir)
    manual = _supplier_settings("llm_step", mode=StepMode.MANUAL)
    _persist_supplier_settings(data_dir, manual)
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(
        scheduled_tick=True,
        supplier="feed",
        step="llm_step",
    )

    assert code == "idle"
    assert cube.calls == []
    assert len(_supplier_items(data_dir, "queued")) == 1
    assert _read_supplier_settings(data_dir, "llm_step") == manual
    connection = _connection(data_dir)
    try:
        state = get_state(connection, _SUPPLIER_OWNER, "llm_step")
    finally:
        connection.close()
    assert state.last_tick_at is not None
    assert alerts == []


def test_manual_supplier_pass_runs_in_manual_without_touching_guard(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    alerts: list[tuple[str, datetime]],
) -> None:
    add_supplier(data_dir, "feed")
    _enqueue_supplier(data_dir)
    manual = _supplier_settings("llm_step", mode=StepMode.MANUAL, limit=2)
    _persist_supplier_settings(data_dir, manual)
    state = StepState(2, 4, "2026-11-23T10:00:00+00:00", None, None, _NOW_TEXT, "old")
    connection = _connection(data_dir)
    try:
        upsert_state(connection, _SUPPLIER_OWNER, "llm_step", state, _NOW_TEXT)
        connection.commit()
    finally:
        connection.close()
    cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    code = llm_module.llm_tick.fn(supplier="feed", step="llm_step")

    assert code == "done"
    assert len(cube.calls) == 1
    assert len(_supplier_items(data_dir, "done")) == 1
    assert _read_supplier_settings(data_dir, "llm_step") == manual
    connection = _connection(data_dir)
    try:
        assert get_state(connection, _SUPPLIER_OWNER, "llm_step") == state
    finally:
        connection.close()
    assert alerts == []


def test_local_tick_serves_supplier_local_step(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps = [
        {"id": "local_step", "cube": "prompts", "inputs": {}, "config": {}},
        {"id": "llm_step", "cube": "llm", "inputs": {}, "config": {}},
        {
            "id": "stash",
            "cube": "stash",
            "inputs": {},
            "config": {"supplier_id": "feed", "type": "video"},
        },
    ]
    add_supplier(data_dir, "feed", variants={"main": {"type": "video", "steps": steps}})
    _enqueue_supplier(data_dir)
    local_cube = _FakeCube("prompts", WorkType.LOCAL, _ok)
    llm_cube = _FakeCube("llm", WorkType.LLM, _ok)
    monkeypatch.setattr(
        local_module,
        "default_registry",
        lambda: _registry(local_cube, llm_cube),
    )

    code = local_module.local_tick.fn(
        scheduled_tick=True,
        supplier="feed",
        step="local_step",
    )

    assert code == "done"
    assert len(local_cube.calls) == 1
    assert local_cube.calls[0][2].owner_id == _SUPPLIER_OWNER
    assert llm_cube.calls == []


def test_supplier_idle_trips_guard_and_sends_alert(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    alerts: list[tuple[str, datetime]],
) -> None:
    add_supplier(data_dir, "feed")
    _enqueue_supplier(data_dir)
    manual = _supplier_settings("llm_step", mode=StepMode.AUTO, limit=1, max_idle_ticks=2)
    _persist_supplier_settings(data_dir, manual)
    cube = _FakeCube("llm", WorkType.LLM, _retry)
    monkeypatch.setattr(llm_module, "default_registry", lambda: _registry(cube))

    first = llm_module.llm_tick.fn(scheduled_tick=True, supplier="feed", step="llm_step")
    second = llm_module.llm_tick.fn(scheduled_tick=True, supplier="feed", step="llm_step")

    assert first == "retry"
    assert second == "retry"
    assert len(alerts) == 1
    assert "supplier/feed" in alerts[0][0]
    connection = _connection(data_dir)
    try:
        state = get_state(connection, _SUPPLIER_OWNER, "llm_step")
    finally:
        connection.close()
    assert state.tripped_at is not None
    assert _read_supplier_settings(data_dir, "llm_step").mode is StepMode.MANUAL


def test_generate_tick_runs_supplier_generate_step(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps = [
        {"id": "gen_step", "cube": "comfy", "inputs": {}, "config": {}},
        {
            "id": "stash",
            "cube": "stash",
            "inputs": {},
            "config": {"supplier_id": "feed", "type": "video"},
        },
    ]
    add_supplier(
        data_dir,
        "feed",
        variants={"main": {"type": "video", "steps": steps}},
    )
    _enqueue_supplier(data_dir)
    _persist_supplier_settings(
        data_dir,
        _supplier_settings("gen_step", mode=StepMode.AUTO, limit=1),
    )
    comfy = _FakeCube("comfy", WorkType.GENERATE, _ok)
    stash = _FakeCube("stash", WorkType.LOCAL, _ok)
    monkeypatch.setattr(
        generate_module,
        "default_registry",
        lambda: _registry(comfy, stash),
    )

    code = generate_module.generate_tick.fn(
        scheduled_tick=True,
        supplier="feed",
        step="gen_step",
    )

    assert code == "done"
    assert len(comfy.calls) == 1
    assert comfy.calls[0][2].owner_id == _SUPPLIER_OWNER
    assert len(_supplier_items(data_dir, "done")) == 1


def test_generate_tick_rejects_profile_and_supplier_together() -> None:
    with pytest.raises(ValueError, match="взаимоисключ"):
        generate_module.generate_tick.fn(
            scheduled_tick=True,
            profile="dating/profile_1",
            supplier="feed",
        )
