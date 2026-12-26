"""Hermetic integration tests of the idempotent GPU generate tick worker."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.unit.common.profile_helpers import add_recipe_profile

from content_factory.config.settings import GeneratorSettings, get_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import generator_servers
from content_factory.db import production_items as queue
from content_factory.db.connection import connect
from content_factory.db.item_queries import list_items
from content_factory.db.lock import GENERATOR_LOCK, lock_path, try_acquire
from content_factory.db.server_journal import ServerJournal
from content_factory.db.steps import get_settings as read_step_settings
from content_factory.db.steps import get_state, upsert_settings, upsert_state
from content_factory.exceptions.generator import ComfyError, RentError
from content_factory.flows.generate_tick import flow as flow_module
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.schemas.steps.settings import StepMode, StepSettings, StepState
from content_factory.services.cubes import CubeRegistry
from content_factory.services.cubes import registry as registry_module
from content_factory.services.cubes.comfy import ComfyCube
from content_factory.services.cubes.download import DownloadCube
from content_factory.services.cubes.runner import EnqueueItem, enqueue_items
from content_factory.services.cubes.server import ServerCube
from content_factory.services.cubes.server_tracker import PassServerTracker
from content_factory.services.profiles import get_profile
from content_factory.services.steps import service as step_service
from content_factory.services.steps.catalog import profile_variants
from content_factory.services.steps.generate_tick import run_generate_tick

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
_NOW_TEXT = _NOW.isoformat()
_CONFIG = GeneratorConfig(target=20, refill_at=2)
_GRAPH = {"1": {"class_type": "TestNode", "inputs": {"value": "1"}}}
_SERVER = {
    "contract_id": "c1",
    "ip": "1.2.3.4",
    "port": 40000,
    "gpu": "L40S",
    "image": "img",
}


class _Fatal(BaseException):
    """Unexpected fatal error escaping the step runner."""


class _BoomCube:
    """Cube that rents nothing but fails after the server step succeeded."""

    @property
    def passport(self) -> CubePassport:
        return CubePassport(name="boom", work_type=WorkType.GENERATE, description="boom")

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        del items, config, context
        raise _Fatal("boom")


class _FakeComfy:
    """Controllable ComfyUI port with queue, history, health and downloads."""

    def __init__(
        self,
        *,
        histories: dict[str, Any] | None = None,
        auto_history: bool = True,
        queue_payload: dict[str, Any] | None = None,
        history_all_payload: dict[str, Any] | None = None,
        payload: bytes = b"video-bytes",
        stats_fail_after: int | None = None,
        submit_errors: list[Exception] | None = None,
    ) -> None:
        self.histories = dict(histories or {})
        self.auto_history = auto_history
        self.queue_payload = queue_payload or {"queue_running": [], "queue_pending": []}
        self.history_all_payload = history_all_payload or {}
        self.payload = payload
        self.stats_fail_after = stats_fail_after
        self.submit_errors = list(submit_errors or [])
        self.stats_calls = 0
        self.submitted: list[dict[str, Any]] = []
        self.downloads: list[Any] = []
        self.next_prompt = 0

    def submit(
        self,
        graph: dict[str, Any],
        *,
        extra_data: Mapping[str, Any] | None = None,
    ) -> str:
        del extra_data
        if self.submit_errors:
            raise self.submit_errors.pop(0)
        self.next_prompt += 1
        self.submitted.append(graph)
        return f"p{self.next_prompt}"

    def history(self, prompt_id: str) -> Any:
        if prompt_id in self.histories:
            return self.histories[prompt_id]
        if self.auto_history and self.submitted:
            return _history()
        return None

    def history_all(self) -> dict[str, Any]:
        return dict(self.history_all_payload)

    def queue(self) -> dict[str, Any]:
        return dict(self.queue_payload)

    def system_stats(self) -> dict[str, Any]:
        self.stats_calls += 1
        if self.stats_fail_after is not None and self.stats_calls > self.stats_fail_after:
            raise RuntimeError("health down")
        return {"system": {}}

    def download(self, output: Any) -> bytes:
        self.downloads.append(output)
        return self.payload

    def close(self) -> None:
        pass


def _history() -> dict[str, Any]:
    return {
        "outputs": {
            "1": {
                "gifs": [
                    {"filename": "out.mp4", "subfolder": "", "type": "output"},
                ]
            }
        }
    }


class _Provider:
    """In-memory Vast.ai account with verified destroy semantics."""

    def __init__(
        self,
        *,
        offers: list[dict[str, Any]] | None = None,
        instances: dict[str, dict[str, Any]] | None = None,
        fail_destroy: bool = False,
    ) -> None:
        self.offers = list(
            offers
            if offers is not None
            else [{"id": "o1", "public_ipaddr": "1.2.3.4", "dph_total": 0.4}]
        )
        self.instances = dict(instances or {})
        self.created: list[dict[str, Any]] = []
        self.destroyed: list[str] = []
        self.searches = 0
        self.fail_destroy = fail_destroy

    def search_offers(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        self.searches += 1
        return [dict(offer) for offer in self.offers]

    def create_instance(self, config: dict[str, Any]) -> str:
        self.created.append(dict(config))
        contract_id = f"c{len(self.created)}"
        self.instances[contract_id] = {
            "id": contract_id,
            "public_ipaddr": "1.2.3.4",
            "ports": {"8188/tcp": [{"HostPort": "40000"}]},
            "gpu_name": "L40S",
            "image_uuid": config.get("image", "img"),
            "label": config.get("label", ""),
            "start_date": time.time(),
        }
        return contract_id

    def show_instance(self, contract_id: str) -> dict[str, Any]:
        instance = self.instances.get(str(contract_id))
        if instance is None:
            raise RentError(f"Instance {contract_id} not found")
        return dict(instance)

    def list_instances(self) -> list[dict[str, Any]]:
        return [dict(instance) for instance in self.instances.values()]

    def destroy_instance(self, contract_id: str) -> bool:
        self.destroyed.append(str(contract_id))
        if self.fail_destroy:
            return False
        self.instances.pop(str(contract_id), None)
        return True


@pytest.fixture(autouse=True)
def _flow_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GENERATOR_OUTPUT_DIR", str(tmp_path / "generated"))
    get_settings.cache_clear()
    monkeypatch.setattr(step_service, "_send_trip_alert", lambda _connection, _text, now: now)
    monkeypatch.setattr(step_service, "save_alert_time", lambda *_args, **_kwargs: None)
    yield
    get_settings.cache_clear()


def _connection(data_dir: Path) -> Any:
    return connect(data_dir / DB_DIR / DB_FILENAME)


def _settings(data_dir: Path) -> GeneratorSettings:
    return GeneratorSettings(
        output_dir=data_dir / "generated",
        vast_api_token="token",
        server_ready_timeout=60,
        comfy_health_timeout=10,
        rent_pool_size=1,
    )


def _registry(
    data_dir: Path,
    provider: _Provider,
    journal: Any,
    comfy: _FakeComfy,
) -> CubeRegistry:
    generator_settings = _settings(data_dir)

    def server_factory() -> ServerCube:
        return ServerCube(
            generator_settings,
            provider=provider,
            journal=journal,
            transport=comfy,
            sleep=lambda _seconds: None,
        )

    def comfy_factory() -> ComfyCube:
        return ComfyCube(
            generator_settings,
            provider=provider,
            journal=journal,
            transport=comfy,
            sleep=lambda _seconds: None,
        )

    def download_factory() -> DownloadCube:
        return DownloadCube(
            generator_settings,
            provider=provider,
            journal=journal,
            transport=comfy,
        )

    return CubeRegistry(
        {
            "server": server_factory,
            "comfy": comfy_factory,
            "download": download_factory,
        }
    )


_SERVER_STEP = {
    "id": "server",
    "cube": "server",
    "config": {
        "profile": {
            "name": "dating/profile_1",
            "gpu": "L40S",
            "image": "img",
            "max_cost": 1.0,
        }
    },
}


def _add_profile(data_dir: Path, steps: list[dict[str, Any]]) -> None:
    add_recipe_profile(
        data_dir,
        variants={"main": {"type": "video", "steps": steps}},
    )


def _enqueue(
    data_dir: Path,
    *,
    item_key: str = "item-1",
    inputs: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
    step_id: str | None = None,
) -> None:
    connection = _connection(data_dir)
    try:
        if step_id is not None:
            queue.enqueue(
                connection,
                profile_id="dating/profile_1",
                variant_id="main",
                item_key=item_key,
                step_id=step_id,
                inputs=inputs or {},
                state=state,
                now=_NOW,
            )
            connection.commit()
            return
        profile = get_profile(data_dir, "dating/profile_1")
        variants = profile_variants(profile)
        enqueue_items(
            connection,
            "dating/profile_1",
            variants,
            [EnqueueItem(item_key=item_key, inputs=inputs or {})],
            _NOW,
        )
    finally:
        connection.close()


def _set_auto_settings(data_dir: Path, *step_ids: str, **overrides: Any) -> list[StepSettings]:
    saved: list[StepSettings] = []
    connection = _connection(data_dir)
    try:
        for step_id in step_ids:
            values: dict[str, Any] = {
                "profile_id": "dating/profile_1",
                "step": step_id,
                "mode": StepMode.AUTO,
                "target": 0,
                "refill_at": 0,
                "limit": 5,
                "max_errors": 3,
                "max_idle_ticks": 6,
            }
            values.update(overrides)
            settings = StepSettings(**values)
            upsert_settings(connection, settings, _NOW_TEXT)
            saved.append(settings)
        connection.commit()
    finally:
        connection.close()
    return saved


def _read_settings(data_dir: Path, step_id: str) -> StepSettings:
    connection = _connection(data_dir)
    try:
        return read_step_settings(
            connection,
            "dating/profile_1",
            step_id,
            _CONFIG,
            WorkType.GENERATE,
        )
    finally:
        connection.close()


def _read_state(data_dir: Path, step_id: str) -> StepState:
    connection = _connection(data_dir)
    try:
        return get_state(connection, "dating/profile_1", step_id)
    finally:
        connection.close()


def _items(data_dir: Path, status: str | None = None) -> list[queue.ProductionItem]:
    connection = _connection(data_dir)
    try:
        return list_items(connection, "dating/profile_1", status=status, limit=100)
    finally:
        connection.close()


def _journal_row(data_dir: Path, server_id: str) -> generator_servers.GeneratorServerRow:
    connection = _connection(data_dir)
    try:
        row = generator_servers.get_row(connection, server_id)
    finally:
        connection.close()
    assert row is not None
    return row


def _journal_by_contract(
    data_dir: Path,
    contract_id: str = "c1",
) -> generator_servers.GeneratorServerRow:
    connection = _connection(data_dir)
    try:
        row = generator_servers.get_by_contract(connection, contract_id)
    finally:
        connection.close()
    assert row is not None
    return row


def _seed_journal(
    data_dir: Path,
    *,
    server_id: str = "s1",
    contract_id: str = "c1",
    status: str = "ready",
) -> None:
    connection = _connection(data_dir)
    try:
        generator_servers.insert_renting(
            connection,
            server_id=server_id,
            run_id="generate-worker",
            profile="dating/profile_1",
            gpu="L40S",
            image="img",
            cost_per_hour=0.4,
            now=_NOW_TEXT,
        )
        if contract_id is not None:
            generator_servers.bind_contract(connection, server_id, contract_id, _NOW_TEXT)
        if status == "ready":
            generator_servers.mark_ready(
                connection,
                server_id,
                ip="1.2.3.4",
                port=40000,
                gpu="L40S",
                image="img",
                cost_per_hour=0.4,
                now=_NOW_TEXT,
            )
        connection.commit()
    finally:
        connection.close()


def _run(
    data_dir: Path,
    provider: _Provider,
    comfy: _FakeComfy,
    *,
    scheduled: bool = True,
    profile: str | None = None,
    step: str | None = None,
    extra_cube: Callable[[], Any] | None = None,
    journal: Any = None,
    tracker: PassServerTracker | None = None,
) -> Any:
    if journal is None:
        journal = ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    registry = _registry(data_dir, provider, journal, comfy)
    if extra_cube is not None:
        registry.register("boom", extra_cube)
    if tracker is None:
        tracker = PassServerTracker(provider=provider, journal=journal, sleep=lambda _seconds: None)
    connection = _connection(data_dir)
    try:
        return run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=scheduled,
            profile=profile,
            step=step,
            registry=registry,
            now=_NOW,
            tracker=tracker,
        )
    finally:
        connection.close()


def test_generate_tick_rents_runs_comfy_downloads_and_destroys_server(
    tmp_path: Path,
) -> None:
    _add_profile(
        tmp_path,
        [
            dict(_SERVER_STEP),
            {
                "id": "comfy",
                "cube": "comfy",
                "config": {"stages": [{"graph": _GRAPH, "outputs": {"video": "1"}}]},
                "inputs": {"server": {"$step": "server", "output": "server"}},
            },
            {
                "id": "download",
                "cube": "download",
                "config": {"outputs": {"video": "video.mp4"}},
                "inputs": {"outputs": {"$step": "comfy", "output": "outputs"}},
            },
        ],
    )
    _enqueue(tmp_path)
    _set_auto_settings(tmp_path, "server", "comfy", "download")
    provider = _Provider()
    comfy = _FakeComfy()

    report = _run(tmp_path, provider, comfy, profile="dating/profile_1")

    assert report.code() == "done"
    assert len(provider.created) == 1
    assert provider.created[0]["label"] == "content-factory-generator"
    assert provider.destroyed == ["c1"]
    assert provider.instances == {}
    row = _journal_by_contract(tmp_path, "c1")
    assert row.status == generator_servers.DESTROYED
    assert row.destroyed_at is not None
    assert len(comfy.submitted) == 1
    output = tmp_path / "work" / "dating" / "profile_1" / "video.mp4"
    assert output.read_bytes() == b"video-bytes"
    done = _items(tmp_path, "done")
    assert {item.step_id for item in done} == {"server", "comfy", "download"}
    final = next(item for item in done if item.step_id == "download")
    assert final.state["server"]["contract_id"] == "c1"
    assert final.state["downloads"]["video"]["status"] == "completed"


def test_generate_tick_busy_lock_returns_busy_without_claims_or_rental(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_profile(tmp_path, [dict(_SERVER_STEP)])
    _enqueue(tmp_path, inputs={"prompt": "hello"})
    lock = try_acquire(lock_path(tmp_path / DB_DIR, GENERATOR_LOCK))
    assert lock is not None

    def forbidden() -> Any:
        raise AssertionError("busy tick must not build cubes")

    monkeypatch.setattr(flow_module, "default_registry", forbidden)
    try:
        code = flow_module.generate_tick.fn(
            scheduled_tick=True,
            profile="dating/profile_1",
            step="server",
        )
        assert try_acquire(lock_path(tmp_path / DB_DIR, GENERATOR_LOCK)) is None
    finally:
        lock.release()

    assert code == "generator_busy"
    assert len(_items(tmp_path, "queued")) == 1


def test_generate_tick_releases_lock_after_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(flow_module, "run_generate_tick", broken)

    with pytest.raises(RuntimeError, match="boom"):
        flow_module.generate_tick.fn(scheduled_tick=False)

    lock = try_acquire(lock_path(tmp_path / DB_DIR, GENERATOR_LOCK))
    assert lock is not None
    lock.release()


def test_scheduled_tick_skips_manual_generate_step_without_renting(
    tmp_path: Path,
) -> None:
    _add_profile(tmp_path, [dict(_SERVER_STEP)])
    _enqueue(tmp_path)
    provider = _Provider()
    comfy = _FakeComfy()

    report = _run(tmp_path, provider, comfy, profile="dating/profile_1", step="server")

    assert report.code() == "idle"
    result = report.results[0]
    assert result.outcome.value == "skipped"
    assert result.reason == "режим manual"
    assert provider.searches == 0
    assert provider.created == []
    assert comfy.submitted == []
    assert len(_items(tmp_path, "queued")) == 1
    state = _read_state(tmp_path, "server")
    assert state.last_tick_at is not None
    assert state.idle_ticks == 0
    assert state.error_streak == 0


def test_forced_generate_pass_runs_manual_step_without_guard_or_settings_mutation(
    tmp_path: Path,
) -> None:
    _add_profile(tmp_path, [dict(_SERVER_STEP)])
    _enqueue(tmp_path)
    connection = _connection(tmp_path)
    try:
        manual = StepSettings(
            profile_id="dating/profile_1",
            step="server",
            mode=StepMode.MANUAL,
            target=0,
            refill_at=0,
            limit=1,
            max_errors=3,
            max_idle_ticks=6,
        )
        upsert_settings(connection, manual, _NOW_TEXT)
        sentinel = StepState(2, 4, "2026-11-23T10:00:00+00:00", None, None, _NOW_TEXT, "old")
        upsert_state(connection, "dating/profile_1", "server", sentinel, _NOW_TEXT)
        connection.commit()
    finally:
        connection.close()
    provider = _Provider()
    comfy = _FakeComfy()

    report = _run(
        tmp_path,
        provider,
        comfy,
        scheduled=False,
        profile="dating/profile_1",
        step="server",
    )

    assert report.code() == "done"
    assert provider.created and provider.destroyed == ["c1"]
    assert _read_settings(tmp_path, "server") == manual
    assert _read_state(tmp_path, "server") == sentinel
    assert len(_items(tmp_path, "done")) == 1


def test_generate_tick_adopts_live_journal_server_without_new_rental(
    tmp_path: Path,
) -> None:
    _add_profile(tmp_path, [dict(_SERVER_STEP)])
    _enqueue(tmp_path)
    _set_auto_settings(tmp_path, "server")
    live = {
        "id": "c1",
        "public_ipaddr": "1.2.3.4",
        "ports": {"8188/tcp": [{"HostPort": "40000"}]},
        "gpu_name": "L40S",
        "image_uuid": "img",
        "label": "content-factory-generator",
        "start_date": time.time(),
    }
    provider = _Provider(instances={"c1": live})
    comfy = _FakeComfy()
    _seed_journal(tmp_path, status="ready")

    report = _run(tmp_path, provider, comfy, profile="dating/profile_1", step="server")

    assert report.code() == "done"
    assert provider.created == []
    assert provider.destroyed == ["c1"]
    assert _journal_row(tmp_path, "s1").status == generator_servers.DESTROYED
    assert len(_items(tmp_path, "done")) == 1


def test_generate_tick_lost_server_retries_without_rent_then_next_tick_rents_fresh(
    tmp_path: Path,
) -> None:
    _add_profile(tmp_path, [dict(_SERVER_STEP)])
    _enqueue(tmp_path)
    _set_auto_settings(tmp_path, "server")
    _seed_journal(tmp_path, status="ready")
    provider = _Provider(offers=[{"id": "o1", "public_ipaddr": "1.2.3.4", "dph_total": 0.4}])
    comfy = _FakeComfy()

    first = _run(tmp_path, provider, comfy, profile="dating/profile_1", step="server")

    assert first.code() == "retry"
    assert provider.created == []
    assert _journal_row(tmp_path, "s1").status == generator_servers.LOST
    assert len(_items(tmp_path, "failed")) == 0
    assert len(_items(tmp_path, "queued")) == 1

    second = _run(tmp_path, provider, comfy, profile="dating/profile_1", step="server")

    assert second.code() == "done"
    assert len(provider.created) == 1
    assert provider.destroyed == ["c1"]
    assert len(_items(tmp_path, "done")) == 1


def test_generate_tick_failed_teardown_leaves_destroying_and_next_tick_retries(
    tmp_path: Path,
) -> None:
    _add_profile(tmp_path, [dict(_SERVER_STEP)])
    _enqueue(tmp_path)
    _set_auto_settings(tmp_path, "server")
    provider = _Provider(fail_destroy=True)
    comfy = _FakeComfy()

    first = _run(tmp_path, provider, comfy, profile="dating/profile_1", step="server")

    assert first.code() == "done"
    row = _journal_by_contract(tmp_path, "c1")
    assert row.status == generator_servers.DESTROYING
    assert row.last_error is not None
    assert row.destroyed_at is None
    assert "c1" in provider.instances

    provider.fail_destroy = False
    _run(tmp_path, provider, comfy, profile="dating/profile_1", step="server")

    assert _journal_by_contract(tmp_path, "c1").status == generator_servers.DESTROYED
    assert provider.instances == {}


def test_generate_tick_resumes_comfy_intent_by_adopting_queue_prompt(
    tmp_path: Path,
) -> None:
    _add_profile(
        tmp_path,
        [
            {
                "id": "comfy",
                "cube": "comfy",
                "config": {"stages": [{"graph": _GRAPH, "outputs": {"video": "1"}}]},
            }
        ],
    )
    _enqueue(
        tmp_path,
        step_id="comfy",
        inputs={"server": dict(_SERVER)},
        state={"server": dict(_SERVER)},
    )
    _set_auto_settings(tmp_path, "comfy")
    live = {
        "id": "c1",
        "public_ipaddr": "1.2.3.4",
        "ports": {"8188/tcp": [{"HostPort": "40000"}]},
        "gpu_name": "L40S",
        "image_uuid": "img",
        "label": "content-factory-generator",
        "start_date": time.time(),
    }
    provider = _Provider(instances={"c1": live})
    comfy = _FakeComfy(
        histories={"p1": _history()},
        auto_history=False,
        queue_payload={
            "queue_running": [["1", "p1", _GRAPH, {"content_factory_item": "item-1"}, ["1"]]],
            "queue_pending": [],
        },
    )
    _seed_journal(tmp_path, status="ready")

    report = _run(tmp_path, provider, comfy, profile="dating/profile_1", step="comfy")

    assert report.code() == "done"
    assert comfy.submitted == []
    assert provider.created == []
    assert provider.destroyed == ["c1"]
    done = _items(tmp_path, "done")
    assert len(done) == 1
    assert done[0].outputs["outputs"]["video"]["filename"] == "out.mp4"


def test_generate_tick_destroys_rented_server_in_finally_on_exception(
    tmp_path: Path,
) -> None:
    registry_module.register("boom", _BoomCube)
    try:
        _add_profile(
            tmp_path,
            [
                dict(_SERVER_STEP),
                {
                    "id": "boom",
                    "cube": "boom",
                    "inputs": {"server": {"$step": "server", "output": "server"}},
                },
            ],
        )
        _enqueue(tmp_path)
        _set_auto_settings(tmp_path, "server", "boom")
        provider = _Provider()
        comfy = _FakeComfy()

        with pytest.raises(_Fatal, match="boom"):
            _run(
                tmp_path,
                provider,
                comfy,
                profile="dating/profile_1",
                extra_cube=_BoomCube,
            )
    finally:
        registry_module.reset()

    assert provider.destroyed == ["c1"]
    assert provider.instances == {}
    assert _journal_by_contract(tmp_path, "c1").status == generator_servers.DESTROYED


class _OrderJournal:
    """Real ServerJournal proxy recording lifecycle calls in order."""

    def __init__(self, inner: Any, events: list[str]) -> None:
        self._inner = inner
        self._events = events

    def start(self, **kwargs: Any) -> str:
        self._events.append("renting")
        return self._inner.start(**kwargs)

    def bind(self, server_id: str, contract_id: str) -> None:
        self._events.append("bind")
        self._inner.bind(server_id, contract_id)

    def ready(self, server_id: str, connection: Any, cost: float | None) -> None:
        self._events.append("ready")
        self._inner.ready(server_id, connection, cost)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _OrderProvider(_Provider):
    """Provider recording external create calls around real semantics."""

    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self._events = events

    def create_instance(self, config: dict[str, Any]) -> str:
        self._events.append("create")
        return super().create_instance(config)


def test_generate_tick_journal_order_renting_create_bind_ready(
    tmp_path: Path,
) -> None:
    _add_profile(tmp_path, [dict(_SERVER_STEP)])
    _enqueue(tmp_path)
    _set_auto_settings(tmp_path, "server")
    events: list[str] = []
    journal = _OrderJournal(ServerJournal(tmp_path / DB_DIR / DB_FILENAME), events)
    provider = _OrderProvider(events)
    comfy = _FakeComfy()

    report = _run(
        tmp_path,
        provider,
        comfy,
        profile="dating/profile_1",
        step="server",
        journal=journal,
    )

    assert report.code() == "done"
    assert events[:4] == ["renting", "create", "bind", "ready"]
    assert _journal_by_contract(tmp_path, "c1").status == generator_servers.DESTROYED


def test_generate_tick_adopts_renting_row_bound_before_ready(tmp_path: Path) -> None:
    _add_profile(tmp_path, [dict(_SERVER_STEP)])
    _enqueue(tmp_path)
    _set_auto_settings(tmp_path, "server")
    _seed_journal(tmp_path, status="renting")
    live = {
        "id": "c1",
        "public_ipaddr": "1.2.3.4",
        "ports": {"8188/tcp": [{"HostPort": "40000"}]},
        "gpu_name": "L40S",
        "image_uuid": "img",
        "label": "content-factory-generator",
        "start_date": time.time(),
    }
    provider = _Provider(instances={"c1": live})
    comfy = _FakeComfy()

    report = _run(tmp_path, provider, comfy, profile="dating/profile_1", step="server")

    assert report.code() == "done"
    assert provider.created == []
    assert provider.destroyed == ["c1"]
    assert _journal_row(tmp_path, "s1").status == generator_servers.DESTROYED
    done = _items(tmp_path, "done")
    assert len(done) == 1
    assert done[0].state["server"]["contract_id"] == "c1"
    assert done[0].state["server"]["server_id"] == "s1"


@pytest.mark.parametrize(
    ("profile", "step"),
    [
        ("bad/profile id!", None),
        ("dating/missing", None),
        ("dating/profile_1", "bad step!"),
        ("dating/profile_1", "missing"),
    ],
)
def test_generate_tick_bad_filters_return_idle_without_server_touch(
    tmp_path: Path,
    profile: str,
    step: str | None,
) -> None:
    _add_profile(tmp_path, [dict(_SERVER_STEP)])
    _enqueue(tmp_path)
    _set_auto_settings(tmp_path, "server")
    provider = _Provider()
    comfy = _FakeComfy()

    report = _run(
        tmp_path,
        provider,
        comfy,
        profile=profile,
        step=step,
    )

    assert report.code() == "idle"
    assert report.results == ()
    assert provider.searches == 0
    assert provider.created == []
    assert len(_items(tmp_path, "queued")) == 1


def test_generate_tick_permanent_comfy_error_fails_and_still_destroys_server(
    tmp_path: Path,
) -> None:
    _add_profile(
        tmp_path,
        [
            dict(_SERVER_STEP),
            {
                "id": "comfy",
                "cube": "comfy",
                "config": {"stages": [{"graph": _GRAPH, "outputs": {"video": "1"}}]},
                "inputs": {"server": {"$step": "server", "output": "server"}},
            },
        ],
    )
    _enqueue(tmp_path)
    _set_auto_settings(tmp_path, "server", "comfy")
    provider = _Provider()
    comfy = _FakeComfy(submit_errors=[ComfyError("ComfyUI: ошибка HTTP 400")])

    report = _run(tmp_path, provider, comfy, profile="dating/profile_1")

    assert report.code() in {"failed", "partial"}
    assert provider.destroyed == ["c1"]
    assert provider.instances == {}
    assert _journal_by_contract(tmp_path, "c1").status == generator_servers.DESTROYED
    failed = _items(tmp_path, "failed")
    assert len(failed) == 1
    assert failed[0].reason and "400" in failed[0].reason


def test_generate_tick_resumes_downloaded_file_without_redownload_and_tears_down(
    tmp_path: Path,
) -> None:
    _add_profile(
        tmp_path,
        [
            {
                "id": "download",
                "cube": "download",
                "config": {"outputs": {"video": "out.mp4"}},
            }
        ],
    )
    work_dir = tmp_path / "work" / "dating" / "profile_1"
    work_dir.mkdir(parents=True)
    destination = work_dir / "out.mp4"
    destination.write_bytes(b"video-bytes")
    artifact = {
        "filename": "out.mp4",
        "subfolder": "",
        "type": "output",
        "server": dict(_SERVER),
    }
    state = {
        "server": dict(_SERVER),
        "downloads": {
            "video": {
                "status": "intent",
                "destination": str(destination),
                "artifact": {
                    "filename": "out.mp4",
                    "subfolder": "",
                    "type": "output",
                },
                "prior": None,
            }
        },
    }
    _enqueue(
        tmp_path,
        step_id="download",
        inputs={"outputs": {"video": artifact}},
        state=state,
    )
    _set_auto_settings(tmp_path, "download")
    live = {
        "id": "c1",
        "public_ipaddr": "1.2.3.4",
        "ports": {"8188/tcp": [{"HostPort": "40000"}]},
        "gpu_name": "L40S",
        "image_uuid": "img",
        "label": "content-factory-generator",
        "start_date": time.time(),
    }
    provider = _Provider(instances={"c1": live})
    comfy = _FakeComfy()
    _seed_journal(tmp_path, status="ready")

    report = _run(
        tmp_path,
        provider,
        comfy,
        profile="dating/profile_1",
        step="download",
    )

    assert report.code() == "done"
    assert comfy.downloads == []
    assert destination.read_bytes() == b"video-bytes"
    assert provider.destroyed == ["c1"]
    assert _journal_row(tmp_path, "s1").status == generator_servers.DESTROYED
    done = _items(tmp_path, "done")
    assert len(done) == 1
    assert done[0].state["downloads"]["video"]["status"] == "completed"
