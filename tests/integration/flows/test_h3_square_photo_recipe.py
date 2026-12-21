"""Hermetic end-to-end proof for the H3 square photo recipe profile."""

from __future__ import annotations

import importlib.util
import io
import json
import shutil
import zipfile
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from PIL import Image
from tests.unit.common.delivery_helpers import touch_photo
from tests.unit.common.profile_helpers import seed_catalog

from content_factory.api.app import create_app
from content_factory.config.settings import get_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import production_items as queue
from content_factory.flows.generate_tick import flow as gen_module
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubeResult,
    WorkType,
)
from content_factory.schemas.steps.settings import StepMode, StepSettings, StepState
from content_factory.services.cubes import CheckCube, PublishCube, SidecarCube
from content_factory.services.profiles.registry import index_profile
from content_factory.services.steps import service as step_service
from content_factory.services.steps.generate_tick import run_generate_tick

_FIXTURES = Path(__file__).parent / "fixtures" / "h3_square"
_ENCODE_GRAPH = _FIXTURES / "h3_encode_graph.json"
_SAMPLE_GRAPH = _FIXTURES / "h3_sample_graph.json"
_NOW = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
_NOW_TEXT = _NOW.isoformat()
_CONFIG = GeneratorConfig(target=20, refill_at=2)


def _load_module(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


_TICK = _load_module("_h3_tick_flows", "test_tick_flows.py")
_GEN = _load_module("_h3_generate_tick", "test_generate_tick.py")


@pytest.fixture(autouse=True)
def _flow_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CONTENT_FACTORY_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("VAST_API_KEY", raising=False)
    monkeypatch.delenv("TITLES_MODEL", raising=False)
    get_settings.cache_clear()
    monkeypatch.setattr(step_service, "_send_trip_alert", lambda _connection, _text, now: now)
    monkeypatch.setattr(step_service, "save_alert_time", lambda *_args, **_kwargs: None)
    yield
    get_settings.cache_clear()


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path


def _setup_recipe(data_dir: Path) -> str:
    profile_dir = data_dir / "profiles" / "dating" / "profile_1"
    profile_dir.mkdir(parents=True, exist_ok=True)
    for path in _FIXTURES.iterdir():
        shutil.copy2(path, profile_dir / path.name)
    index_profile(data_dir, "dating/profile_1")
    for step in _STEP_CUBES:
        _TICK._persist_settings(data_dir, _TICK._settings(step))
    return "dating/profile_1"


def _enqueue(
    data_dir: Path,
    *,
    step_id: str | None = None,
    key: str = "item-1",
    inputs: Mapping[str, Any] | None = None,
    state: Mapping[str, Any] | None = None,
) -> None:
    if step_id is not None:
        connection = _TICK._connection(data_dir)
        try:
            queue.enqueue(
                connection,
                profile_id="dating/profile_1",
                variant_id="photo",
                item_key=key,
                step_id=step_id,
                inputs=dict(inputs or {}),
                state=dict(state) if state is not None else None,
                now=_NOW,
            )
            connection.commit()
        finally:
            connection.close()
        return
    _TICK._enqueue(data_dir, "dating/profile_1", key)


def _items(data_dir: Path, status: str | None = None) -> list[queue.ProductionItem]:
    return _TICK._items(data_dir, status)


_CUBE_TYPES = {
    "server": WorkType.GENERATE,
    "comfy": WorkType.GENERATE,
    "download": WorkType.GENERATE,
    "clef": WorkType.LLM,
    "llm": WorkType.LLM,
    "check": WorkType.LOCAL,
    "sidecar": WorkType.LOCAL,
    "publish": WorkType.LOCAL,
}
_STEP_CUBES = {
    "server": "server",
    "comfy": "comfy",
    "download": "download",
    "clef": "clef",
    "signature": "llm",
    "check": "check",
    "sidecar": "sidecar",
    "publish": "publish",
}
_STEP_OUTPUTS = {
    "server": {"server": "server-ref"},
    "comfy": {"comfy": "comfy-ref"},
    "download": {"photo": "work/dating/profile_1/item-1/photo.png"},
    "clef": {"ok": True},
    "signature": {"text": "caption"},
    "check": {"ok": True},
    "sidecar": {"sidecar": "work/dating/profile_1/item-1/sidecar.json"},
    "publish": {"ok": True},
}
_WORK_MODULE = {
    WorkType.GENERATE: gen_module,
    WorkType.LLM: _TICK.llm_module,
    WorkType.LOCAL: _TICK.local_module,
}
_WORK_FN = {
    WorkType.GENERATE: gen_module.generate_tick,
    WorkType.LLM: _TICK.llm_module.llm_tick,
    WorkType.LOCAL: _TICK.local_module.local_tick,
}


def _ok_cube(name: str, outputs: Mapping[str, Any] | None = None) -> Any:
    handler, _ = _record(outputs=dict(outputs or {"ok": True}))
    return _TICK._FakeCube(name, _CUBE_TYPES[name], handler)


def _full_registry(*overrides: Any) -> Any:
    cubes = {name: _ok_cube(name) for name in _CUBE_TYPES}
    for cube in overrides:
        cubes[cube.passport.name] = cube
    return _TICK._registry(*cubes.values())


def _run_step(
    data_dir: Path,
    profile_id: str,
    step: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    scheduled: bool = True,
    overrides: tuple[Any, ...] = (),
) -> str:
    cube_name = _STEP_CUBES[step]
    overrides = overrides or (_ok_cube(cube_name, _STEP_OUTPUTS[step]),)
    registry = _full_registry(*overrides)
    work_type = _CUBE_TYPES[cube_name]
    module = _WORK_MODULE[work_type]
    fn = _WORK_FN[work_type]
    monkeypatch.setattr(module, "default_registry", lambda: registry)
    return str(fn.fn(scheduled_tick=scheduled, profile=profile_id, step=step))


def _seed_to_step(
    data_dir: Path,
    profile_id: str,
    target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del profile_id, monkeypatch
    connection = _TICK._connection(data_dir)
    try:
        for step in (
            "server",
            "comfy",
            "download",
            "clef",
            "signature",
            "check",
            "sidecar",
            "publish",
        ):
            if step == target:
                queue.enqueue(
                    connection,
                    profile_id="dating/profile_1",
                    variant_id="photo",
                    item_key="item-1",
                    step_id=target,
                    inputs={},
                    state={"server": dict(_GEN._SERVER)},
                    now=_NOW,
                )
                break
            queue.enqueue(
                connection,
                profile_id="dating/profile_1",
                variant_id="photo",
                item_key="item-1",
                step_id=step,
                inputs={},
                now=_NOW,
                state={"server": dict(_GEN._SERVER)},
            )
            claimed = queue.claim(
                connection,
                profile_id="dating/profile_1",
                owner="seed",
                now=_NOW,
                limit=1,
                variant_id="photo",
                step_id=step,
            )
            assert len(claimed) == 1
            assert queue.mark_ok(
                connection,
                profile_id="dating/profile_1",
                variant_id="photo",
                item_key="item-1",
                step_id=step,
                owner="seed",
                now=_NOW,
                outputs=_STEP_OUTPUTS[step],
            )
        connection.commit()
    finally:
        connection.close()


def _record(
    status: CubeOutcomeStatus = CubeOutcomeStatus.OK,
    reason: str = "",
    *,
    outputs: Mapping[str, Any] | None = None,
) -> Any:
    calls: list[Any] = []
    payload = dict(outputs if outputs is not None else {"text": "caption", "ok": True})

    def handler(
        items: tuple[CubeItem, ...],
        config: Mapping[str, Any],
        context: CubeContext,
    ) -> CubeResult:
        calls.append((items, config, context))
        return CubeResult(
            outcomes=tuple(
                CubeOutcome(
                    key=item.key,
                    status=status,
                    reason=reason,
                    outputs=payload,
                )
                for item in items
            )
        )

    return handler, calls


def test_h3_square_fixtures_are_small_clean_data() -> None:
    files = sorted(path for path in _FIXTURES.rglob("*") if path.is_file())
    assert files
    for path in files:
        assert path.suffix in {".json", ".yaml", ".txt"}, path
        assert path.stat().st_size < 64 * 1024, path
        text = path.read_text(encoding="utf-8")
        assert "/tmp" not in text, path
        assert "instance_id" not in text, path
        assert "billing" not in text.lower(), path
        assert "vast_api" not in text.lower(), path
        assert "api_key" not in text.lower(), path
        if path.suffix == ".json":
            json.loads(text)

    profile = yaml.safe_load((_FIXTURES / "profile.yaml").read_text(encoding="utf-8"))
    for legacy_key in ("count", "width", "height", "frames", "fps", "image", "gpu", "max_cost"):
        assert legacy_key not in profile
    assert "recipe" in profile and "variants" in profile["recipe"]
    assert profile["profile_type"] == "posts"

    encode = json.loads(_ENCODE_GRAPH.read_text(encoding="utf-8"))
    sample = json.loads(_SAMPLE_GRAPH.read_text(encoding="utf-8"))
    assert encode["1"]["inputs"]["clip_name"] == "qwen3vl_32b_minimax_h3_int8_convrot.safetensors"
    assert encode["1"]["inputs"]["type"] == "minimax"
    assert encode["2"]["inputs"] == {"clip": ["1", 0], "width": 2304, "height": 4096}
    assert sample["1"]["inputs"]["unet_name"] == "minimax_h3_image_pruned_int8_convrot.safetensors"
    assert sample["4"]["inputs"]["seed"] == 60001
    assert sample["4"]["inputs"]["steps"] == 6
    assert sample["4"]["inputs"]["cfg"] == 1.0
    assert sample["7"]["inputs"]["width"] == 1080
    assert sample["7"]["inputs"]["height"] == 1080
    assert sample["7"]["inputs"]["foreground_width"] == 608
    assert sample["7"]["inputs"]["x"] == 236
    assert sample["7"]["inputs"]["darken"] == "#D9D9D9"


def test_manual_skip_vs_manual_pass_for_generation_step(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_id = _setup_recipe(data_dir)
    _enqueue(data_dir, step_id="server")
    handler, calls = _record()
    cube = _TICK._FakeCube("server", WorkType.GENERATE, handler)
    provider = _GEN._Provider()
    comfy = _GEN._FakeComfy()
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)

    manual = StepSettings(
        profile_id=profile_id,
        step="server",
        mode=StepMode.MANUAL,
        target=0,
        refill_at=0,
        limit=5,
        max_errors=3,
        max_idle_ticks=6,
    )
    _TICK._persist_settings(data_dir, manual)
    sentinel = StepState(2, 4, "2026-11-23T10:00:00+00:00", None, None, _NOW_TEXT, "old")
    _TICK._persist_state(data_dir, "server", sentinel)

    def run_tick(scheduled: bool) -> Any:
        connection = _TICK._connection(data_dir)
        try:
            return run_generate_tick(
                connection,
                data_dir=data_dir,
                config=_CONFIG,
                scheduled=scheduled,
                profile=profile_id,
                step="server",
                registry=_full_registry(cube),
                now=_NOW,
                tracker=_GEN.PassServerTracker(
                    provider=provider, journal=journal, sleep=lambda _s: None
                ),
            )
        finally:
            connection.close()

    skipped_report = run_tick(True)
    assert skipped_report.code() == "idle"
    assert skipped_report.results[0].outcome.value == "skipped"
    assert calls == []
    assert provider.searches == 0
    assert provider.created == []
    assert comfy.submitted == []
    assert _TICK._read_settings(data_dir, "server") == manual
    assert _TICK._read_state(data_dir, "server") == sentinel
    assert len(_items(data_dir, "queued")) == 1

    passed_report = run_tick(False)
    assert passed_report.code() == "done"
    assert len(calls) == 1
    assert _TICK._read_settings(data_dir, "server") == manual
    assert _TICK._read_state(data_dir, "server") == sentinel
    assert provider.searches == 0
    assert len(_items(data_dir, "done")) == 1


def test_server_crash_resume_adopts_prompt_and_verified_destroy(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_id = _setup_recipe(data_dir)
    sample_graph = json.loads(_SAMPLE_GRAPH.read_text(encoding="utf-8"))
    connection = _TICK._connection(data_dir)
    try:
        queue.enqueue(
            connection,
            profile_id=profile_id,
            variant_id="photo",
            item_key="item-1",
            step_id="server",
            inputs={},
            now=_NOW,
            state={"server": dict(_GEN._SERVER)},
        )
        claimed = queue.claim(
            connection,
            profile_id=profile_id,
            owner="seed",
            now=_NOW,
            limit=1,
            variant_id="photo",
            step_id="server",
        )
        assert len(claimed) == 1
        assert queue.mark_ok(
            connection,
            profile_id=profile_id,
            variant_id="photo",
            item_key="item-1",
            step_id="server",
            owner="seed",
            now=_NOW,
            outputs={"server": dict(_GEN._SERVER)},
        )
        connection.commit()
    finally:
        connection.close()
    _enqueue(
        data_dir,
        step_id="comfy",
        inputs={"server": dict(_GEN._SERVER)},
        state={"server": dict(_GEN._SERVER)},
    )
    _GEN._seed_journal(data_dir, status="ready")
    live = {
        "id": "c1",
        "public_ipaddr": "1.2.3.4",
        "ports": {"8188/tcp": [{"HostPort": "40000"}]},
        "gpu_name": "L40S",
        "image_uuid": "img",
        "label": "content-factory-generator",
        "start_date": 1_700_000_000.0,
    }
    provider = _GEN._Provider(instances={"c1": live})
    comfy = _GEN._FakeComfy(
        histories={
            "p1": {
                "outputs": {
                    "7": {
                        "images": [
                            {
                                "filename": "h3split_01_sq_00001_.png",
                                "subfolder": "",
                                "type": "output",
                            }
                        ]
                    }
                }
            }
        },
        auto_history=False,
        queue_payload={
            "queue_running": [["1", "p1", sample_graph, {}, ["7"]]],
            "queue_pending": [],
        },
        payload=b"png-bytes",
    )
    events: list[str] = []
    journal = _LifecycleJournal(_GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME), events)
    registry = _GEN._registry(data_dir, provider, journal, comfy)
    for name in ("clef", "llm", "check", "sidecar", "publish"):
        registry.register(name, lambda name=name: _ok_cube(name))
    tracker = _GEN.PassServerTracker(provider=provider, journal=journal, sleep=lambda _s: None)
    connection = _TICK._connection(data_dir)
    try:
        report = run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=True,
            profile=profile_id,
            step="comfy",
            registry=registry,
            now=_NOW,
            tracker=tracker,
        )
    finally:
        connection.close()

    failed = _items(data_dir, "failed")
    assert report.code() == "done", [(item.step_id, item.reason) for item in failed]
    assert comfy.submitted == []
    assert provider.created == []
    assert provider.destroyed == ["c1"]
    assert provider.instances == {}
    assert _GEN._journal_by_contract(data_dir, "c1").status == "destroyed"
    done = _items(data_dir, "done")
    comfy_done = [item for item in done if item.step_id == "comfy"]
    assert len(comfy_done) == 1
    assert comfy_done[0].outputs["outputs"]["photo"]["filename"] == "h3split_01_sq_00001_.png"
    assert [item.step_id for item in _items(data_dir, "queued")] == ["download"]
    assert [item.step_id for item in _items(data_dir, "failed")] == []
    assert "destroying" in events and "destroyed" in events


class _LifecycleJournal:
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

    def destroying(self, server_id: str, error: str | None = None) -> None:
        self._events.append("destroying")
        self._inner.destroying(server_id, error)

    def destroyed(self, server_id: str) -> None:
        self._events.append("destroyed")
        self._inner.destroyed(server_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _LifecycleProvider:
    def __init__(self, inner: Any, events: list[str]) -> None:
        self._inner = inner
        self._events = events

    def create_instance(self, config: dict[str, Any]) -> str:
        self._events.append("create")
        return self._inner.create_instance(config)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def test_h3_recipe_server_lifecycle_journal_order(
    data_dir: Path,
) -> None:
    profile_id = _setup_recipe(data_dir)
    _enqueue(data_dir, step_id="server")
    events: list[str] = []
    provider = _LifecycleProvider(_GEN._Provider(), events)
    comfy = _GEN._FakeComfy()
    journal = _LifecycleJournal(_GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME), events)
    registry = _GEN._registry(data_dir, provider, journal, comfy)
    for name in ("clef", "llm", "check", "sidecar", "publish"):
        registry.register(name, lambda name=name: _ok_cube(name))
    tracker = _GEN.PassServerTracker(provider=provider, journal=journal, sleep=lambda _s: None)
    connection = _TICK._connection(data_dir)
    try:
        report = run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=True,
            profile=profile_id,
            step="server",
            registry=registry,
            now=_NOW,
            tracker=tracker,
        )
    finally:
        connection.close()

    assert report.code() == "done"
    assert events == ["renting", "create", "bind", "ready", "destroying", "destroyed"]
    assert provider.created and provider.created[0]["label"] == "content-factory-generator"
    assert provider.destroyed == ["c1"]
    assert provider.instances == {}
    row = _GEN._journal_by_contract(data_dir, "c1")
    assert row.status == "destroyed"
    done = _items(data_dir, "done")
    assert len(done) == 1
    assert done[0].step_id == "server"


def test_h3_recipe_destroy_failure_keeps_server_destroying(
    data_dir: Path,
) -> None:
    profile_id = _setup_recipe(data_dir)
    _enqueue(data_dir, step_id="server")
    events: list[str] = []
    provider = _LifecycleProvider(_GEN._Provider(fail_destroy=True), events)
    comfy = _GEN._FakeComfy()
    journal = _LifecycleJournal(_GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME), events)
    tracker = _GEN.PassServerTracker(provider=provider, journal=journal, sleep=lambda _s: None)
    registry = _GEN._registry(data_dir, provider, journal, comfy)
    for name in ("clef", "llm", "check", "sidecar", "publish"):
        registry.register(name, lambda name=name: _ok_cube(name))
    connection = _TICK._connection(data_dir)
    try:
        report = run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=True,
            profile=profile_id,
            step="server",
            registry=registry,
            now=_NOW,
            tracker=tracker,
        )
    finally:
        connection.close()

    assert report.code() == "done"
    assert events[:5] == ["renting", "create", "bind", "ready", "destroying"]
    assert "destroyed" not in events
    row = _GEN._journal_by_contract(data_dir, "c1")
    assert row.status == "destroying"
    assert row.last_error
    assert row.destroyed_at is None
    assert "c1" in provider.instances


def test_clef_reject_stops_chain_before_llm_and_publish(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_id = _setup_recipe(data_dir)
    _seed_to_step(data_dir, profile_id, "clef", monkeypatch)
    reject_handler, reject_calls = _record(CubeOutcomeStatus.REJECTED, "clef: anatomy too low")
    rejected = _TICK._FakeCube("clef", WorkType.LLM, reject_handler)
    llm_handler, llm_calls = _record()
    llm = _TICK._FakeCube("llm", WorkType.LLM, llm_handler)
    local_handler, local_calls = _record()
    local = _TICK._FakeCube("check", WorkType.LOCAL, local_handler)

    code = _run_step(
        data_dir,
        profile_id,
        "clef",
        monkeypatch,
        overrides=(rejected, llm, local),
    )
    assert code in {"partial", "rejected"}
    assert len(reject_calls) == 1
    assert llm_calls == []
    items = _items(data_dir, "rejected")
    assert len(items) == 1
    assert items[0].reason and "anatomy" in items[0].reason
    later_steps = {"clef", "signature", "check", "sidecar", "publish"}
    assert [item for item in _items(data_dir, "done") if item.step_id in later_steps] == []
    assert len(_items(data_dir)) == 4
    assert not list((data_dir / "content").rglob("*")) if (data_dir / "content").exists() else True

    assert _run_step(
        data_dir,
        profile_id,
        "signature",
        monkeypatch,
        overrides=(llm, local),
    ) in {"idle", "done"}
    assert llm_calls == []
    assert local_calls == []


def test_transient_retry_keeps_item_queued_then_succeeds_without_duplicates(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_id = _setup_recipe(data_dir)
    _seed_to_step(data_dir, profile_id, "signature", monkeypatch)
    calls: list[str] = []
    attempts = {"n": 0}

    def handler(
        items: tuple[CubeItem, ...], config: Mapping[str, Any], context: CubeContext
    ) -> CubeResult:
        calls.append("call")
        attempts["n"] += 1
        if attempts["n"] == 1:
            return CubeResult(
                outcomes=tuple(
                    CubeOutcome(key=item.key, status=CubeOutcomeStatus.RETRY, reason="upstream 503")
                    for item in items
                )
            )
        return CubeResult(
            outcomes=tuple(
                CubeOutcome(key=item.key, status=CubeOutcomeStatus.OK, outputs={"text": "caption"})
                for item in items
            )
        )

    cube = _TICK._FakeCube("llm", WorkType.LLM, handler)
    first = _run_step(
        data_dir,
        profile_id,
        "signature",
        monkeypatch,
        overrides=(cube,),
    )
    assert first == "retry"
    queued = _items(data_dir, "queued")
    assert len(queued) == 1
    assert queued[0].reason and "503" in queued[0].reason
    assert _items(data_dir, "failed") == []
    assert len(_items(data_dir)) == 5

    second = _run_step(
        data_dir,
        profile_id,
        "signature",
        monkeypatch,
        overrides=(cube,),
    )
    assert second == "done"
    assert len(calls) == 2
    assert len(_items(data_dir, "done")) == 5
    assert _items(data_dir, "failed") == []
    all_items = _items(data_dir)
    assert len(all_items) == 6
    assert [item.step_id for item in all_items].count("signature") == 1
    assert [item.step_id for item in _items(data_dir, "queued")] == ["check"]


def test_check_sidecar_publish_and_photo_delivery(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = yaml.safe_load((_FIXTURES / "profile.yaml").read_text(encoding="utf-8"))
    steps = {step["id"]: step for step in profile["recipe"]["variants"]["photo"]["steps"]}
    _setup_recipe(data_dir)
    work = data_dir / "work" / "h3"
    work.mkdir(parents=True)
    photo = work / "dating_profile_1_post_h3sq.png"
    Image.new("RGB", (1080, 1080), (10, 20, 30)).save(photo, format="PNG")
    context = CubeContext(data_dir=data_dir, work_dir=work)

    checked = (
        CheckCube()
        .run(
            [CubeItem(key="item-1", inputs={"media": str(photo)})],
            steps["check"]["config"],
            context=context,
        )
        .outcomes[0]
    )
    assert checked.status is CubeOutcomeStatus.OK
    assert checked.outputs["width"] == 1080 and checked.outputs["height"] == 1080

    small = work / "small.png"
    Image.new("RGB", (100, 100), (10, 20, 30)).save(small, format="PNG")
    wrong = (
        CheckCube()
        .run(
            [CubeItem(key="item-1", inputs={"media": str(small)})],
            steps["check"]["config"],
            context=context,
        )
        .outcomes[0]
    )
    assert wrong.status is CubeOutcomeStatus.REJECTED
    assert wrong.reason and "1080" in wrong.reason

    sidecar_cube = (
        SidecarCube()
        .run(
            [
                CubeItem(
                    key="item-1",
                    inputs={
                        "media": str(photo),
                        "payload": {
                            "type": "photo",
                            "language": "ru",
                            "text": "caption",
                        },
                    },
                )
            ],
            steps["sidecar"]["config"],
            context=context,
        )
        .outcomes[0]
    )
    assert sidecar_cube.status is CubeOutcomeStatus.OK
    sidecar = Path(sidecar_cube.outputs["sidecar"])
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {
        "type": "photo",
        "language": "ru",
        "text": "caption",
    }

    publish_config = dict(steps["publish"]["config"])
    item = CubeItem(key="item-1", inputs={"media": str(photo), "sidecar": str(sidecar)})
    published = PublishCube().run([item], publish_config, context=context).outcomes[0]
    assert published.status is CubeOutcomeStatus.OK
    destination = data_dir / "content" / "dating" / "ru" / "dating_profile_1_post_h3sq.png"
    destination_sidecar = destination.with_suffix(".json")
    assert destination.is_file() and destination_sidecar.is_file()

    again = PublishCube().run([item], publish_config, context=context).outcomes[0]
    assert again.status is CubeOutcomeStatus.OK
    assert again.outputs == published.outputs

    original_bytes = destination_sidecar.read_bytes()
    sidecar.write_text(
        json.dumps({"type": "photo", "language": "ru", "text": "other"}),
        encoding="utf-8",
    )
    collision = PublishCube().run([item], publish_config, context=context).outcomes[0]
    assert collision.status is CubeOutcomeStatus.FAILED
    assert destination_sidecar.read_bytes() == original_bytes

    seed_catalog(data_dir, themes=(), languages=("ru",), targets={"ru": 150})
    destination.write_bytes(photo.read_bytes())
    touch_photo(destination, photo.read_bytes(), text="caption")
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_TOKEN", "delivery-secret")
    get_settings.cache_clear()
    client = TestClient(create_app())
    headers = {"Authorization": "Bearer delivery-secret"}
    response = client.post(
        "/api/v1/content/deliveries",
        json={
            "count": 1,
            "request_id": str(uuid4()),
            "language": "ru",
            "profile": "dating/profile_1",
            "type": "photo",
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.png", "001.json"]
        assert archive.read("001.png") == photo.read_bytes()
        assert json.loads(archive.read("001.json"))["text"] == "caption"

    general_photo = data_dir / "content" / "general" / "ru" / "post.jpg"
    general_photo.parent.mkdir(parents=True, exist_ok=True)
    general_photo.write_bytes(b"photo")
    general_photo.with_suffix(".json").write_text(
        json.dumps({"text": "Текст поста"}, ensure_ascii=False), encoding="utf-8"
    )
    touch_photo(general_photo, b"photo", text="Текст поста")
    rejected = client.post(
        "/api/v1/content/deliveries",
        json={"count": 1, "request_id": str(uuid4()), "language": "ru", "type": "photo"},
        headers=headers,
    )
    assert rejected.status_code == 422
    assert general_photo.is_file()
