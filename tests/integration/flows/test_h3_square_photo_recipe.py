"""Hermetic end-to-end proof for the H3 square photo recipe profile."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
import zipfile
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from PIL import Image
from tests.unit.common.profile_helpers import seed_catalog

from content_factory.api.app import create_app
from content_factory.config.settings import GeneratorSettings, get_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import production_items as queue
from content_factory.db import raw_pool as raw_pool_db
from content_factory.db.item_queries import list_items, list_journal
from content_factory.db.steps import get_settings as read_step_settings
from content_factory.db.steps import get_state, upsert_state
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
from content_factory.schemas.stock.layout import ContentType
from content_factory.services.cubes import (
    CheckCube,
    ClaimCube,
    ClefCube,
    ComfyCube,
    DownloadCube,
    LlmCube,
    OverlayCube,
    PublishCube,
    ServerCube,
    SidecarCube,
    StashCube,
    plan_variants,
    read_variants,
)
from content_factory.services.cubes.runner import EnqueueItem, enqueue_items
from content_factory.services.profiles.registry import index_profile
from content_factory.services.steps import service as step_service
from content_factory.services.steps.generate_tick import run_generate_tick
from content_factory.services.steps.supplier_tick import run_supplier_tick
from content_factory.services.stock import stock_files
from content_factory.services.suppliers import get_supplier
from content_factory.services.suppliers.registry import supplier_owner_id

_FIXTURES = Path(__file__).parent / "fixtures" / "h3_square"
_SUPPLIER_ID = "h3_square"
_SUPPLIER_OWNER = supplier_owner_id(_SUPPLIER_ID)
_SUPPLIER_DIR = _FIXTURES / "suppliers" / _SUPPLIER_ID
_REPO_ROOT = Path(__file__).resolve().parents[3]
_ENCODE_GRAPH = _SUPPLIER_DIR / "h3_encode_graph.json"
_SAMPLE_GRAPH = _SUPPLIER_DIR / "h3_sample_graph.json"
_NOW = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
_NOW_TEXT = _NOW.isoformat()
_CONFIG = GeneratorConfig(target=20, refill_at=2)
_PROFILE_STEP_IDS = ("claim", "check", "materialize", "clef", "signature", "sidecar", "publish")
_SUPPLIER_STEP_IDS = ("server", "comfy", "download", "stash")


def _load_module(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


_TICK = _load_module("_h3_tick_flows", "test_tick_flows.py")
_GEN = _load_module("_h3_generate_tick", "test_generate_tick.py")


def _app_data_snapshot(path: Path) -> tuple[Any, ...] | None:
    """Return a metadata/content snapshot of app_data, or ``None`` if absent."""
    if not path.exists():
        return None
    entries: list[Any] = [("", "root", path.stat().st_mode)]
    for item in sorted(path.rglob("*")):
        rel = str(item.relative_to(path))
        mode = item.stat().st_mode
        if item.is_dir():
            entries.append((rel, "dir", mode))
        elif item.is_file():
            digest = hashlib.sha256(item.read_bytes()).hexdigest()
            entries.append((rel, "file", mode, item.stat().st_size, digest))
        else:
            entries.append((rel, "other", mode))
    return tuple(entries)


@pytest.fixture(autouse=True)
def _flow_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    for key in list(os.environ):
        if key.startswith(("OPENAI_", "VAST_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CONTENT_FACTORY_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_TOKEN", "delivery-secret")
    monkeypatch.setenv("GENERATOR_OUTPUT_DIR", str(tmp_path / "generated"))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("VAST_API_TOKEN", "test-vast-key")
    monkeypatch.setenv("TITLES_MODEL", "writer-model")
    monkeypatch.setenv("GENERATOR_JUDGE_MODEL", "judge-model")
    get_settings.cache_clear()
    monkeypatch.setattr(step_service, "_send_trip_alert", lambda _connection, _text, now: now)
    monkeypatch.setattr(step_service, "save_alert_time", lambda *_args, **_kwargs: None)
    app_data_before = _app_data_snapshot(_REPO_ROOT / "app_data")
    yield
    get_settings.cache_clear()
    assert _app_data_snapshot(_REPO_ROOT / "app_data") == app_data_before


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path


def _setup_recipe(data_dir: Path) -> str:
    profile_dir = data_dir / "profiles" / "dating" / "profile_1"
    profile_dir.mkdir(parents=True, exist_ok=True)
    for path in _FIXTURES.iterdir():
        if path.name == "suppliers":
            continue
        if path.is_dir():
            shutil.copytree(path, profile_dir / path.name)
        else:
            shutil.copy2(path, profile_dir / path.name)
    supplier_dir = data_dir / "suppliers" / _SUPPLIER_ID
    supplier_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(_SUPPLIER_DIR, supplier_dir)
    get_supplier(data_dir, _SUPPLIER_ID)
    index_profile(data_dir, "dating/profile_1")
    for step in _PROFILE_STEP_IDS:
        _TICK._persist_settings(data_dir, _TICK._settings(step))
    for step in _SUPPLIER_STEP_IDS:
        _TICK._persist_settings(data_dir, _TICK._settings(step, profile_id=_SUPPLIER_OWNER))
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


def _enqueue_supplier(
    data_dir: Path,
    *,
    step_id: str | None = None,
    key: str = "item-1",
    inputs: Mapping[str, Any] | None = None,
    state: Mapping[str, Any] | None = None,
) -> None:
    connection = _TICK._connection(data_dir)
    try:
        if step_id is not None:
            queue.enqueue(
                connection,
                profile_id=_SUPPLIER_OWNER,
                variant_id="photo",
                item_key=key,
                step_id=step_id,
                inputs=dict(inputs or {}),
                state=dict(state) if state is not None else None,
                now=_NOW,
            )
            connection.commit()
            return
        supplier = get_supplier(data_dir, _SUPPLIER_ID)
        enqueue_items(
            connection,
            _SUPPLIER_OWNER,
            list(supplier.variants.values()),
            [
                EnqueueItem(
                    item_key=key,
                    inputs=dict(inputs or {}),
                    state=dict(state or {}),
                )
            ],
            _NOW,
        )
    finally:
        connection.close()


def _supplier_items(
    data_dir: Path,
    status: str | None = None,
) -> list[queue.ProductionItem]:
    connection = _TICK._connection(data_dir)
    try:
        return list_items(connection, _SUPPLIER_OWNER, status=status)
    finally:
        connection.close()


def _read_supplier_settings(data_dir: Path, step: str) -> StepSettings:
    connection = _TICK._connection(data_dir)
    try:
        return read_step_settings(connection, _SUPPLIER_OWNER, step, _CONFIG, WorkType.GENERATE)
    finally:
        connection.close()


def _persist_supplier_state(data_dir: Path, step: str, state: StepState) -> None:
    connection = _TICK._connection(data_dir)
    try:
        upsert_state(connection, _SUPPLIER_OWNER, step, state, _NOW_TEXT)
        connection.commit()
    finally:
        connection.close()


def _read_supplier_state(data_dir: Path, step: str) -> StepState:
    connection = _TICK._connection(data_dir)
    try:
        return get_state(connection, _SUPPLIER_OWNER, step)
    finally:
        connection.close()


_CUBE_TYPES = {
    "server": WorkType.GENERATE,
    "comfy": WorkType.GENERATE,
    "download": WorkType.GENERATE,
    "claim": WorkType.LOCAL,
    "stash": WorkType.LOCAL,
    "overlay": WorkType.LOCAL,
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
    "claim": "claim",
    "stash": "stash",
    "clef": "clef",
    "signature": "llm",
    "check": "check",
    "materialize": "overlay",
    "sidecar": "sidecar",
    "publish": "publish",
}
_PHOTO_NAME = "dating_profile_1_post_h3sq.png"


def _media_path(data_dir: Path) -> Path:
    return data_dir / "work" / "dating" / "profile_1" / _PHOTO_NAME


def _published_photo(data_dir: Path) -> Path:
    return data_dir / "content" / "dating" / "ru" / _PHOTO_NAME


def _step_outputs(data_dir: Path, step: str) -> dict[str, Any]:
    media = _media_path(data_dir)
    published = _published_photo(data_dir)
    raw_id = hashlib.sha256(f"{_SUPPLIER_ID}:photo:item-1".encode()).hexdigest()
    outputs = {
        "server": {"server": dict(_GEN._SERVER)},
        "comfy": {
            "comfy": "comfy-ref",
            "outputs": {
                "photo": {
                    "filename": "h3split_01_sq_00001_.png",
                    "subfolder": "",
                    "type": "output",
                }
            },
        },
        "download": {"files": {"photo": str(media)}},
        "claim": {
            "raw_id": raw_id,
            "supplier_id": _SUPPLIER_ID,
            "variant_id": "photo",
            "type": "photo",
            "path": f"raw/{_SUPPLIER_ID}/photo/{raw_id}.png",
            "media": str(media),
            "claim_index": 1,
        },
        "stash": {
            "raw_id": raw_id,
            "supplier_id": _SUPPLIER_ID,
            "variant_id": "photo",
            "type": "photo",
            "path": f"raw/{_SUPPLIER_ID}/photo/{raw_id}.png",
            "media": str(media),
        },
        "clef": {"scores": {"sharp": 0.1, "anatomy": 0.1}, "verdict": True},
        "signature": {
            "text": json.dumps({"text": "caption"}),
            "data": {"text": "caption"},
            "model": "writer-model",
        },
        "check": {
            "media": str(media),
            "kind": "image",
            "width": 1080,
            "height": 1080,
            "bytes": media.stat().st_size if media.is_file() else 1,
        },
        "materialize": {"media": str(media), "kind": "image"},
        "sidecar": {"sidecar": str(media.with_suffix(".json"))},
        "publish": {
            "media": str(published),
            "sidecar": str(published.with_suffix(".json")),
        },
    }
    return dict(outputs[step])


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


class _ClefTransport:
    def __init__(self, answers: list[Any]) -> None:
        self._answers = answers
        self.calls: list[dict[str, Any]] = []

    def scores(self, png: bytes, questions: dict[str, dict[str, Any]]) -> dict[str, Any]:
        self.calls.append({"png": png, "questions": questions})
        index = min(len(self.calls) - 1, len(self._answers) - 1)
        answer = self._answers[index]
        if isinstance(answer, Exception):
            raise answer
        return answer


class _LlmTransport:
    def __init__(self, answers: list[Any]) -> None:
        self._answers = answers
        self.payloads: list[dict[str, Any]] = []

    def complete(self, payload: dict[str, Any]) -> str:
        self.payloads.append(payload)
        index = min(len(self.payloads) - 1, len(self._answers) - 1)
        answer = self._answers[index]
        if isinstance(answer, Exception):
            raise answer
        return str(answer)


def _llm_settings(**overrides: Any) -> GeneratorSettings:
    values: dict[str, Any] = {
        "OPENAI_BASE_URL": "http://llm.test/v1",
        "OPENAI_API_KEY": "fake-openai-key",
        "model": "writer-model",
        "judge_model": "judge-model",
        "clef_model": "clef-model",
    }
    values.update(overrides)
    return GeneratorSettings(**values)


def _clef_cube(transport: Any, **overrides: Any) -> Any:
    return ClefCube(settings=_llm_settings(**overrides), transport=transport)


def _llm_cube(transport: Any, **overrides: Any) -> Any:
    return LlmCube(settings=_llm_settings(**overrides), transport=transport)


def _full_registry(*overrides: Any) -> Any:
    cubes = {name: _ok_cube(name) for name in _CUBE_TYPES}
    clef_config = yaml.safe_load((_FIXTURES / "h3_clef_questions.json").read_text(encoding="utf-8"))
    cubes["clef"] = _clef_cube(_ClefTransport([dict.fromkeys(clef_config["questions"], 0.1)]))
    cubes["llm"] = _llm_cube(_LlmTransport([json.dumps({"text": "caption"})]))
    cubes["claim"] = ClaimCube()
    cubes["stash"] = StashCube()
    cubes["check"] = CheckCube()
    cubes["sidecar"] = SidecarCube()
    cubes["publish"] = PublishCube()
    cubes["overlay"] = OverlayCube()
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
    overrides = overrides or (_ok_cube(cube_name, _step_outputs(data_dir, step)),)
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
        for step in _PROFILE_STEP_IDS:
            if step == target:
                queue.enqueue(
                    connection,
                    profile_id="dating/profile_1",
                    variant_id="photo",
                    item_key="item-1",
                    step_id=target,
                    inputs={},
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
                outputs=_step_outputs(data_dir, step),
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


class _SpyCube:
    """Record calls and delegate to a real cube without changing its result."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls: list[tuple[tuple[CubeItem, ...], Mapping[str, Any], CubeContext]] = []

    @property
    def passport(self) -> Any:
        return self._inner.passport

    def run(
        self,
        items: Any,
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        batch = tuple(items)
        self.calls.append((batch, dict(config), context))
        return self._inner.run(batch, config, context=context)


def _recipe_generate_registry(
    data_dir: Path,
    provider: Any,
    journal: Any,
    comfy: Any,
) -> Any:
    registry = _GEN._registry(data_dir, provider, journal, comfy)
    for name in ("claim", "stash", "overlay", "clef", "llm", "check", "sidecar", "publish"):
        registry.register(name, lambda name=name: _full_registry_cube(name))
    return registry


def test_h3_square_fixtures_are_small_clean_data(
    tmp_path: Path,
) -> None:
    app_data = _REPO_ROOT / "app_data"
    app_data_before = _app_data_snapshot(app_data)
    if app_data_before is None:
        assert not app_data.exists()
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
    assert sample["8"]["class_type"] == "ImageComposite"
    assert sample["8"]["inputs"]["width"] == 1080
    assert sample["8"]["inputs"]["height"] == 1080
    assert sample["8"]["inputs"]["foreground_width"] == 608
    assert sample["8"]["inputs"]["x"] == 236
    assert sample["8"]["inputs"]["y"] == 0
    assert sample["8"]["inputs"]["darken"] == "#D9D9D9"
    assert "filename_prefix" not in sample["8"]["inputs"]
    classes = {node["class_type"] for node in sample.values()}
    assert {
        "UNETLoader",
        "ConditioningLoader",
        "VAELoader",
        "LoadLatent",
        "KSampler",
        "VAEDecode",
        "SaveImage",
        "ImageComposite",
    } <= classes
    for node_id, node in sample.items():
        for value in node["inputs"].values():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str):
                assert value[0] in sample, (node_id, value)
    edges: dict[str, set[str]] = {node_id: set() for node_id in sample}
    for node_id, node in sample.items():
        for value in node["inputs"].values():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str):
                edges[node_id].add(value[0])

    def visit(node: str, path: set[str]) -> None:
        assert node not in path, f"cycle in graph at {node}"
        for target in edges[node]:
            visit(target, path | {node})

    for node_id in sample:
        visit(node_id, set())
    assert sample["4"]["inputs"]["latent_image"] == ["5", 0]
    assert sample["6"]["inputs"]["samples"] == ["4", 0]
    assert sample["7"]["class_type"] == "SaveImage"
    assert sample["7"]["inputs"]["images"] == ["6", 0]
    assert sample["8"]["inputs"]["image"] == ["6", 0]
    assert sample["9"]["class_type"] == "SaveImage"
    assert sample["9"]["inputs"] == {
        "images": ["8", 0],
        "filename_prefix": "h3split_01_sq",
    }

    variants = read_variants(profile, _FIXTURES)
    plans = plan_variants(variants)
    assert [variant.id for variant in variants] == ["photo"]
    assert variants[0].type == "photo"
    assert variants[0].steps[0].id == "claim"
    planned = plans[0].steps
    assert [step.id for step in planned] == list(_PROFILE_STEP_IDS)
    assert [step.cube for step in planned] == [
        "claim",
        "check",
        "overlay",
        "clef",
        "llm",
        "sidecar",
        "publish",
    ]
    assert not {"server", "comfy", "download", "stash"} & {step.cube for step in planned}
    steps_by_id = {step.id: step for step in planned}
    assert steps_by_id["claim"].config == {"supplier": _SUPPLIER_ID, "variant": "photo"}
    assert steps_by_id["clef"].inputs["kind"] == "image"
    assert steps_by_id["check"].inputs["media"] == {"$step": "claim", "output": "media"}
    assert steps_by_id["materialize"].inputs["media"] == {"$step": "check", "output": "media"}
    assert steps_by_id["materialize"].config == {"output": _PHOTO_NAME}
    for step_id in ("clef", "signature", "sidecar", "publish"):
        assert steps_by_id[step_id].inputs["media"] == {
            "$step": "materialize",
            "output": "media",
        }

    supplier_dir = tmp_path / "suppliers" / _SUPPLIER_ID
    supplier_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(_SUPPLIER_DIR, supplier_dir)
    supplier = get_supplier(tmp_path, _SUPPLIER_ID)
    assert supplier.id == _SUPPLIER_ID
    assert supplier.target >= 1
    assert 0 <= supplier.refill_at < supplier.target
    assert set(supplier.variants) == {"photo"}
    supplier_variant = supplier.variants["photo"]
    supplier_planned = plan_variants((supplier_variant,))[0].steps
    assert [step.id for step in supplier_planned] == list(_SUPPLIER_STEP_IDS)
    assert [step.cube for step in supplier_planned] == [
        "server",
        "comfy",
        "download",
        "stash",
    ]
    supplier_steps = {step.id: step for step in supplier_planned}
    assert supplier_variant.steps[-1].cube == "stash"
    assert supplier_steps["stash"].config == {
        "supplier_id": _SUPPLIER_ID,
        "type": "photo",
    }
    assert supplier_steps["comfy"].inputs["server"] == {"$step": "server", "output": "server"}
    assert supplier_steps["download"].inputs["outputs"] == {
        "$step": "comfy",
        "output": "outputs",
    }

    declared = supplier_steps["comfy"].config["stages"][0]["outputs"]["photo"]
    assert declared == "9"
    graph = supplier_steps["comfy"].config["stages"][0]["graph"]
    assert graph == sample
    assert graph[declared]["class_type"] == "SaveImage"
    assert graph[declared]["inputs"]["filename_prefix"] == "h3split_01_sq"
    assert graph[declared]["inputs"]["images"] == ["8", 0]
    assert graph["8"]["class_type"] == "ImageComposite"
    assert graph["7"]["class_type"] == "SaveImage"
    assert graph["7"]["inputs"]["images"] == ["6", 0]

    context = CubeContext(data_dir=_FIXTURES, work_dir=_FIXTURES)
    generator_settings = _GEN._settings(tmp_path)
    provider = _GEN._Provider()
    fake_comfy = _GEN._FakeComfy()
    journal = _GEN.ServerJournal(tmp_path / DB_DIR / DB_FILENAME)
    real_cubes = {
        "server": ServerCube(
            generator_settings,
            provider=provider,
            journal=journal,
            transport=fake_comfy,
            sleep=lambda _seconds: None,
        ),
        "comfy": ComfyCube(
            generator_settings,
            provider=provider,
            journal=journal,
            transport=fake_comfy,
            sleep=lambda _seconds: None,
        ),
        "download": DownloadCube(
            generator_settings,
            provider=provider,
            journal=journal,
            transport=fake_comfy,
        ),
        "claim": ClaimCube(),
        "stash": StashCube(),
        "overlay": OverlayCube(),
        "check": CheckCube(),
        "clef": _clef_cube(
            _ClefTransport(
                [
                    dict.fromkeys(
                        json.loads(
                            (_FIXTURES / "h3_clef_questions.json").read_text(encoding="utf-8")
                        )["questions"],
                        0.1,
                    )
                ]
            )
        ),
        "llm": _llm_cube(_LlmTransport([json.dumps({"text": "caption"})])),
        "sidecar": SidecarCube(),
        "publish": PublishCube(),
    }
    for step in planned:
        result = real_cubes[step.cube].run([], step.config, context=context)
        assert result.outcomes == ()
    supplier_context = CubeContext(data_dir=tmp_path, work_dir=supplier.directory)
    for step in supplier_planned:
        result = real_cubes[step.cube].run([], step.config, context=supplier_context)
        assert result.outcomes == ()

    source_root = Path(__file__).resolve().parents[3] / "src" / "content_factory"
    for source in source_root.rglob("*.py"):
        text = source.read_text(encoding="utf-8")
        for constant in (
            "minimax_h3",
            "h3split_01_sq",
            "h3_clef_questions",
            "dating_profile_1_post_h3sq",
        ):
            assert constant not in text, (source, constant)
    assert _app_data_snapshot(app_data) == app_data_before
    if app_data_before is None:
        assert not app_data.exists()


def test_manual_skip_vs_manual_pass_for_generation_step(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_recipe(data_dir)
    del monkeypatch
    _enqueue_supplier(data_dir, step_id="server")
    provider = _GEN._Provider()
    comfy = _GEN._FakeComfy()
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)

    manual = StepSettings(
        profile_id=_SUPPLIER_OWNER,
        step="server",
        mode=StepMode.MANUAL,
        target=0,
        refill_at=0,
        limit=5,
        max_errors=3,
        max_idle_ticks=6,
    )
    _TICK._persist_settings(data_dir, manual)
    sentinel = StepState(
        2, 4, "2026-11-22T08:00:00+00:00", None, None, "2026-11-22T08:00:00+00:00", "old"
    )
    _persist_supplier_state(data_dir, "server", sentinel)

    def run_tick(scheduled: bool) -> Any:
        connection = _TICK._connection(data_dir)
        try:
            return run_generate_tick(
                connection,
                data_dir=data_dir,
                config=_CONFIG,
                scheduled=scheduled,
                supplier=_SUPPLIER_ID,
                step="server",
                registry=_recipe_generate_registry(data_dir, provider, journal, comfy),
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
    assert provider.searches == 0
    assert provider.created == []
    assert provider.destroyed == []
    assert comfy.submitted == []
    assert _read_supplier_settings(data_dir, "server") == manual
    skipped_state = _read_supplier_state(data_dir, "server")
    assert skipped_state is not None
    assert skipped_state.last_tick_at == _NOW_TEXT
    assert (
        skipped_state.error_streak,
        skipped_state.idle_ticks,
        skipped_state.last_success_at,
        skipped_state.last_progress_at,
        skipped_state.tripped_at,
        skipped_state.trip_reason,
    ) == (
        sentinel.error_streak,
        sentinel.idle_ticks,
        sentinel.last_success_at,
        sentinel.last_progress_at,
        sentinel.tripped_at,
        sentinel.trip_reason,
    )
    assert len(_supplier_items(data_dir, "queued")) == 1
    assert _supplier_items(data_dir, "done") == []

    passed_report = run_tick(False)
    assert passed_report.code() == "done"
    assert _read_supplier_settings(data_dir, "server") == manual
    assert _read_supplier_state(data_dir, "server") == skipped_state
    assert len(provider.created) == 1
    assert provider.destroyed == ["c1"]
    assert comfy.submitted == []
    done = _supplier_items(data_dir, "done")
    assert len(done) == 1
    assert done[0].step_id == "server"
    assert done[0].outputs["server"]["contract_id"] == "c1"
    assert [item.step_id for item in _supplier_items(data_dir, "queued")] == ["comfy"]
    assert [item.step_id for item in _supplier_items(data_dir)] == ["comfy", "server"]


def test_manual_generation_endpoint_runs_one_pass_without_mutating_state(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_id = _setup_recipe(data_dir)
    _enqueue_supplier(data_dir, step_id="server")
    _enqueue(data_dir, step_id="clef")
    manual = StepSettings(
        profile_id=_SUPPLIER_OWNER,
        step="server",
        mode=StepMode.MANUAL,
        target=0,
        refill_at=0,
        limit=5,
        max_errors=3,
        max_idle_ticks=6,
    )
    _TICK._persist_settings(data_dir, manual)
    sentinel = StepState(1, 2, "2026-11-22T08:00:00+00:00", None, None, None, "manual-old")
    _persist_supplier_state(data_dir, "server", sentinel)
    connection = _TICK._connection(data_dir)
    try:
        claimed = queue.claim(
            connection,
            profile_id=profile_id,
            owner="other-worker",
            now=_NOW,
            limit=5,
            variant_id="photo",
            step_id="clef",
        )
        other = [item for item in claimed if item.step_id == "clef"]
        assert len(other) == 1
        connection.commit()
    finally:
        connection.close()

    provider = _GEN._Provider()
    comfy = _GEN._FakeComfy()
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)

    reports: list[Any] = []

    def fake_run(deployment: str, *, parameters: dict[str, Any], timeout: int) -> Any:
        assert deployment == "generate_tick/generate_tick"
        assert parameters["scheduled_tick"] is False
        assert parameters.get("profile") is None
        assert parameters["supplier"] == _SUPPLIER_ID
        assert parameters["step"] == "server"
        assert timeout == 0
        connection = _TICK._connection(data_dir)
        try:
            reports.append(
                run_generate_tick(
                    connection,
                    data_dir=data_dir,
                    config=_CONFIG,
                    scheduled=False,
                    supplier=_SUPPLIER_ID,
                    step="server",
                    registry=_recipe_generate_registry(data_dir, provider, journal, comfy),
                    now=_NOW,
                    tracker=_GEN.PassServerTracker(
                        provider=provider, journal=journal, sleep=lambda _s: None
                    ),
                )
            )
        finally:
            connection.close()
        return SimpleNamespace(id="flow-1")

    import content_factory.api.v1.routes.steps as steps_routes

    monkeypatch.setattr(steps_routes, "start_tick_deployment", fake_run)
    client = TestClient(create_app())
    response = client.post(
        f"/api/v1/production/suppliers/{_SUPPLIER_ID}/server/run",
        headers={"Authorization": "Bearer delivery-secret"},
    )
    assert response.status_code == 202, response.text
    assert response.json() == {
        "profile_id": _SUPPLIER_OWNER,
        "step": "server",
        "status": "started",
        "flow_run_id": "flow-1",
    }
    assert len(reports) == 1 and reports[0].code() == "done"
    assert len(provider.created) == 1
    assert provider.destroyed == ["c1"]
    assert comfy.submitted == []
    assert _read_supplier_settings(data_dir, "server") == manual
    assert _read_supplier_state(data_dir, "server") == sentinel
    assert [item.step_id for item in _supplier_items(data_dir, "queued")] == ["comfy"]
    assert [(item.step_id, item.lease_owner) for item in _items(data_dir, "running")] == [
        ("clef", "other-worker")
    ]


def test_server_crash_resume_adopts_prompt_and_verified_destroy(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_recipe(data_dir)
    sample_graph = json.loads(_SAMPLE_GRAPH.read_text(encoding="utf-8"))
    _seed_done_step(data_dir, "server", {"server": dict(_GEN._SERVER)})
    _enqueue_supplier(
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
    live_foreign = dict(live, id="c2", label="other-project", public_ipaddr="5.6.7.8")
    events: list[str] = []
    provider = _LifecycleProvider(
        _GEN._Provider(instances={"c1": live, "c2": live_foreign}), events
    )
    comfy = _GEN._FakeComfy(
        histories={
            "p1": {
                "outputs": {
                    "9": {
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
        queue_payload={"queue_running": [], "queue_pending": []},
        payload=b"png-bytes",
        history_all_payload={
            "p1": {
                "prompt": [
                    0,
                    "p1",
                    sample_graph,
                    {"content_factory_item": "item-1"},
                    ["9"],
                ],
                "outputs": {
                    "9": {
                        "images": [
                            {
                                "filename": "h3split_01_sq_00001_.png",
                                "subfolder": "",
                                "type": "output",
                            }
                        ]
                    }
                },
            }
        },
    )
    journal = _LifecycleJournal(_GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME), events)
    registry = _GEN._registry(data_dir, provider, journal, comfy)
    for name in ("claim", "stash", "overlay", "clef", "llm", "check", "sidecar", "publish"):
        registry.register(name, lambda name=name: _ok_cube(name))
    tracker = _GEN.PassServerTracker(provider=provider, journal=journal, sleep=lambda _s: None)
    connection = _TICK._connection(data_dir)
    try:
        report = run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=True,
            step="comfy",
            registry=registry,
            now=_NOW,
            tracker=tracker,
        )
    finally:
        connection.close()

    failed = _supplier_items(data_dir, "failed")
    assert report.code() == "done", [(item.step_id, item.reason) for item in failed]
    assert comfy.submitted == []
    assert provider.created == []
    assert comfy.stats_calls >= 1
    assert provider.destroyed == ["c1"]
    assert "c2" in provider.instances
    assert "c1" not in provider.instances
    assert _GEN._journal_by_contract(data_dir, "c1").status == "destroyed"
    done = _supplier_items(data_dir, "done")
    comfy_done = [item for item in done if item.step_id == "comfy"]
    assert len(comfy_done) == 1
    assert comfy_done[0].outputs["outputs"]["photo"]["filename"] == "h3split_01_sq_00001_.png"
    assert [item.step_id for item in _supplier_items(data_dir, "queued")] == ["download"]
    assert _supplier_items(data_dir, "failed") == []
    assert events == ["ready", "destroying", "destroy_verified", "destroyed"]


def _seed_done_step(
    data_dir: Path,
    step: str,
    outputs: Mapping[str, Any],
    *,
    state: Mapping[str, Any] | None = None,
) -> None:
    connection = _TICK._connection(data_dir)
    try:
        queue.enqueue(
            connection,
            profile_id=_SUPPLIER_OWNER,
            variant_id="photo",
            item_key="item-1",
            step_id=step,
            inputs={},
            state=dict(state if state is not None else {"server": dict(_GEN._SERVER)}),
            now=_NOW,
        )
        claimed = queue.claim(
            connection,
            profile_id=_SUPPLIER_OWNER,
            owner="seed",
            now=_NOW,
            limit=1,
            variant_id="photo",
            step_id=step,
        )
        assert len(claimed) == 1
        assert queue.mark_ok(
            connection,
            profile_id=_SUPPLIER_OWNER,
            variant_id="photo",
            item_key="item-1",
            step_id=step,
            owner="seed",
            now=_NOW,
            outputs=dict(outputs),
        )
        connection.commit()
    finally:
        connection.close()


def _comfy_done_outputs(filename: str = "h3split_01_sq_00001_.png") -> dict[str, Any]:
    return {"outputs": {"photo": {"filename": filename, "subfolder": "", "type": "output"}}}


def _seed_adopted_comfy(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    queue_running: bool,
    stats_fail_after: int | None = None,
    outputs_node: str = "9",
) -> tuple[Any, Any, list[str], Any, Any]:
    _setup_recipe(data_dir)
    sample_graph = json.loads(_SAMPLE_GRAPH.read_text(encoding="utf-8"))
    _seed_done_step(data_dir, "server", {"server": dict(_GEN._SERVER)})
    _enqueue_supplier(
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
    live_foreign = dict(live, id="c2", label="other-project", public_ipaddr="5.6.7.8")
    events: list[str] = []
    provider = _LifecycleProvider(
        _GEN._Provider(instances={"c1": live, "c2": live_foreign}), events
    )
    history = {
        "outputs": {
            outputs_node: {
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
    queue_payload = {
        "queue_running": [["1", "p1", sample_graph, {"content_factory_item": "item-1"}, ["9"]]]
        if queue_running
        else [],
        "queue_pending": [],
    }
    comfy = _GEN._FakeComfy(
        histories={"p1": history},
        auto_history=False,
        queue_payload=queue_payload,
        history_all_payload={}
        if queue_running
        else {
            "p1": {
                "prompt": [0, "p1", sample_graph, {"content_factory_item": "item-1"}, ["9"]],
                "outputs": history["outputs"],
            }
        },
        payload=b"\x89PNG\r\n\x1a\ncomplete",
        stats_fail_after=stats_fail_after,
    )
    journal = _LifecycleJournal(_GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME), events)
    registry = _GEN._registry(data_dir, provider, journal, comfy)
    for name in ("claim", "stash", "overlay", "clef", "llm", "check", "sidecar", "publish"):
        registry.register(name, lambda name=name: _full_registry_cube(name))
    return provider, comfy, events, journal, registry


def _full_registry_cube(name: str) -> Any:
    cubes = {cube_name: _ok_cube(cube_name) for cube_name in _CUBE_TYPES}
    if name == "claim":
        cubes[name] = ClaimCube()
    elif name == "stash":
        cubes[name] = StashCube()
    elif name == "overlay":
        cubes[name] = OverlayCube()
    elif name == "clef":
        config = yaml.safe_load((_FIXTURES / "h3_clef_questions.json").read_text(encoding="utf-8"))
        cubes[name] = _clef_cube(_ClefTransport([dict.fromkeys(config["questions"], 0.1)]))
    elif name == "llm":
        cubes[name] = _llm_cube(_LlmTransport([json.dumps({"text": "caption"})]))
    elif name == "check":
        cubes[name] = CheckCube()
    elif name == "sidecar":
        cubes[name] = SidecarCube()
    elif name == "publish":
        cubes[name] = PublishCube()
    return cubes[name]


def test_crash_resume_adopts_active_queue_prompt_only(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, comfy, events, journal, registry = _seed_adopted_comfy(
        data_dir, monkeypatch, queue_running=True
    )
    tracker = _GEN.PassServerTracker(provider=provider, journal=journal, sleep=lambda _s: None)
    connection = _TICK._connection(data_dir)
    try:
        report = run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=True,
            step="comfy",
            registry=registry,
            now=_NOW,
            tracker=tracker,
        )
    finally:
        connection.close()
    assert report.code() == "done"
    assert comfy.stats_calls >= 1
    assert comfy.submitted == []
    assert provider.created == []
    assert provider.destroyed == ["c1"]
    assert "c2" in provider.instances and "c1" not in provider.instances
    assert events == ["ready", "destroying", "destroy_verified", "destroyed"]
    done = [item for item in _supplier_items(data_dir, "done") if item.step_id == "comfy"]
    assert len(done) == 1


def test_adoption_health_failure_retries_without_rental_or_submit(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, comfy, events, journal, registry = _seed_adopted_comfy(
        data_dir, monkeypatch, queue_running=True, stats_fail_after=0
    )
    tracker = _GEN.PassServerTracker(provider=provider, journal=journal, sleep=lambda _s: None)
    connection = _TICK._connection(data_dir)
    try:
        report = run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=True,
            step="comfy",
            registry=registry,
            now=_NOW,
            tracker=tracker,
        )
    finally:
        connection.close()
    assert report.code() == "retry", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert comfy.stats_calls >= 1, [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert comfy.submitted == []
    assert provider.created == []
    queued = [item for item in _supplier_items(data_dir, "queued") if item.step_id == "comfy"]
    assert len(queued) == 1 and queued[0].reason
    assert "attempt" not in queued[0].state
    assert _supplier_items(data_dir, "failed") == []
    assert "destroy_verified" in events


def test_adoption_failure_still_verified_destroys_in_finally(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, comfy, events, journal, registry = _seed_adopted_comfy(
        data_dir, monkeypatch, queue_running=True, outputs_node="1"
    )
    tracker = _GEN.PassServerTracker(provider=provider, journal=journal, sleep=lambda _s: None)
    connection = _TICK._connection(data_dir)
    try:
        report = run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=True,
            step="comfy",
            registry=registry,
            now=_NOW,
            tracker=tracker,
        )
    finally:
        connection.close()
    assert report.code() == "retry", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert comfy.submitted == []
    assert provider.created == []
    assert provider.destroyed == ["c1"]
    assert "c2" in provider.instances and "c1" not in provider.instances
    assert events == ["ready", "destroying", "destroy_verified", "destroyed"]
    assert _GEN._journal_by_contract(data_dir, "c1").status == "destroyed"


def test_download_after_adoption_is_atomic(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_recipe(data_dir)
    _seed_done_step(data_dir, "server", {"server": dict(_GEN._SERVER)})
    _seed_done_step(data_dir, "comfy", _comfy_done_outputs())
    _enqueue_supplier(
        data_dir,
        step_id="download",
        inputs={"outputs": _comfy_done_outputs()["outputs"]},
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
    events: list[str] = []
    provider = _LifecycleProvider(_GEN._Provider(instances={"c1": live}), events)
    payload = b"\x89PNG\r\n\x1a\ncomplete"
    comfy = _GEN._FakeComfy(auto_history=False, payload=payload)
    journal = _LifecycleJournal(_GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME), events)
    registry = _GEN._registry(data_dir, provider, journal, comfy)
    for name in ("claim", "stash", "overlay", "clef", "llm", "check", "sidecar", "publish"):
        registry.register(name, lambda name=name: _full_registry_cube(name))
    tracker = _GEN.PassServerTracker(provider=provider, journal=journal, sleep=lambda _s: None)
    connection = _TICK._connection(data_dir)
    try:
        report = run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=True,
            step="download",
            registry=registry,
            now=_NOW,
            tracker=tracker,
        )
    finally:
        connection.close()
    assert report.code() == "done"
    done = [item for item in _supplier_items(data_dir, "done") if item.step_id == "download"]
    assert len(done) == 1
    downloaded = Path(done[0].outputs["files"]["photo"])
    assert downloaded.is_file()
    assert downloaded.read_bytes() == payload
    leftovers = [
        path
        for path in downloaded.parent.iterdir()
        if path.name != downloaded.name and "tmp" in path.name
    ]
    assert leftovers == []
    assert len(comfy.downloads) == 1
    assert provider.destroyed == ["c1"]
    assert events == ["ready", "destroying", "destroy_verified", "destroyed"]


def test_h3_square_photo_full_chain_without_seeded_rows(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_id = _setup_recipe(data_dir)
    _enqueue_supplier(data_dir)
    provider = _GEN._Provider()
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    buffer = io.BytesIO()
    Image.new("RGB", (1080, 1080), (12, 34, 56)).save(buffer, format="PNG")
    png = buffer.getvalue()
    comfy = _GEN._FakeComfy(
        histories={
            "p1": {
                "outputs": {
                    "9": {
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
        payload=png,
    )
    clef_transport = _ClefTransport([{"sharp": 0.1, "anatomy": 0.2}])
    llm_transport = _LlmTransport([json.dumps({"text": "caption"})])
    check_spy = _SpyCube(CheckCube())
    registry = _GEN._registry(data_dir, provider, journal, comfy)
    registry.register("claim", lambda: ClaimCube())
    registry.register("stash", lambda: StashCube())
    registry.register("clef", lambda: _clef_cube(clef_transport))
    registry.register("llm", lambda: _llm_cube(llm_transport))
    registry.register("check", lambda: check_spy)
    registry.register("overlay", lambda: OverlayCube())
    registry.register("sidecar", lambda: SidecarCube())
    registry.register("publish", lambda: PublishCube())

    connection = _TICK._connection(data_dir)
    try:
        generated = run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=False,
            supplier=_SUPPLIER_ID,
            registry=registry,
            now=_NOW,
            tracker=_GEN.PassServerTracker(
                provider=provider, journal=journal, sleep=lambda _s: None
            ),
        )
    finally:
        connection.close()

    assert generated.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert sorted(item.step_id for item in _supplier_items(data_dir, "done")) == [
        "comfy",
        "download",
        "server",
    ]
    assert [item.step_id for item in _supplier_items(data_dir, "queued")] == ["stash"]
    assert _supplier_items(data_dir, "failed") == []
    assert len(provider.created) == 1
    assert provider.destroyed == ["c1"]
    assert len(comfy.submitted) == 1
    assert len(comfy.downloads) == 1
    supplier_media = data_dir / "work" / "suppliers" / _SUPPLIER_ID / _PHOTO_NAME
    assert supplier_media.is_file()
    assert supplier_media.read_bytes() == png
    assert not (data_dir / "raw").exists()
    assert not (data_dir / "content").exists()

    connection = _TICK._connection(data_dir)
    try:
        stashed = run_supplier_tick(
            connection,
            data_dir=data_dir,
            work_type=WorkType.LOCAL,
            config=_CONFIG,
            scheduled=False,
            supplier=_SUPPLIER_ID,
            step="stash",
            registry=registry,
            now=_NOW,
        )
    finally:
        connection.close()

    assert stashed.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert sorted(item.step_id for item in _supplier_items(data_dir, "done")) == [
        "comfy",
        "download",
        "server",
        "stash",
    ]
    assert _supplier_items(data_dir, "queued") == []
    assert _supplier_items(data_dir, "failed") == []
    raw_id = hashlib.sha256(f"{_SUPPLIER_ID}:photo:item-1".encode()).hexdigest()
    raw_relative = f"raw/{_SUPPLIER_ID}/photo/{raw_id}.png"
    raw_media = data_dir / raw_relative
    assert raw_media.is_file()
    assert raw_media.read_bytes() == png

    def raw_snapshot() -> dict[str, bytes]:
        return {
            path.relative_to(data_dir).as_posix(): path.read_bytes()
            for path in sorted((data_dir / "raw").rglob("*"))
            if path.is_file()
        }

    raw_before = {raw_relative: png}
    assert raw_snapshot() == raw_before
    stash_done = [item for item in _supplier_items(data_dir, "done") if item.step_id == "stash"]
    assert len(stash_done) == 1
    assert stash_done[0].outputs == {
        "raw_id": raw_id,
        "supplier_id": _SUPPLIER_ID,
        "variant_id": "photo",
        "type": "photo",
        "path": raw_relative,
        "media": str(raw_media.resolve()),
    }
    connection = _TICK._connection(data_dir)
    try:
        raw_items = raw_pool_db.list_raw_items(connection, supplier_id=_SUPPLIER_ID)
        assert len(raw_items) == 1
        assert raw_items[0].raw_id == raw_id
        assert raw_items[0].variant_id == "photo"
        assert raw_items[0].content_type == "photo"
        assert raw_items[0].path == raw_relative
        assert raw_pool_db.count_raw_items(connection, supplier_id=_SUPPLIER_ID) == 1
        assert raw_pool_db.count_claims(connection, raw_id) == 0
        supplier = get_supplier(data_dir, _SUPPLIER_ID)
        repeated = enqueue_items(
            connection,
            _SUPPLIER_OWNER,
            list(supplier.variants.values()),
            [EnqueueItem(item_key="item-1")],
            _NOW,
        )
    finally:
        connection.close()
    assert (repeated.created, repeated.skipped) == (0, 1)
    assert sorted(
        path.relative_to(data_dir).as_posix()
        for path in (data_dir / "raw").rglob("*")
        if path.is_file()
    ) == [raw_relative]
    connection = _TICK._connection(data_dir)
    try:
        assert raw_pool_db.count_raw_items(connection, supplier_id=_SUPPLIER_ID) == 1
    finally:
        connection.close()
    assert not (data_dir / "content").exists()

    _enqueue(data_dir, key="item-1")

    def run_recipe_step(step: str) -> str:
        monkeypatch.setattr(_TICK.local_module, "default_registry", lambda: registry)
        monkeypatch.setattr(_TICK.llm_module, "default_registry", lambda: registry)
        if _CUBE_TYPES[_STEP_CUBES[step]] is WorkType.LLM:
            return str(
                _TICK.llm_module.llm_tick.fn(scheduled_tick=True, profile=profile_id, step=step)
            )
        return str(
            _TICK.local_module.local_tick.fn(scheduled_tick=True, profile=profile_id, step=step)
        )

    assert run_recipe_step("claim") == "done"
    claim_done = [item for item in _items(data_dir, "done") if item.step_id == "claim"]
    assert len(claim_done) == 1
    assert claim_done[0].outputs == {
        "raw_id": raw_id,
        "supplier_id": _SUPPLIER_ID,
        "variant_id": "photo",
        "type": "photo",
        "path": raw_relative,
        "media": str(raw_media.resolve()),
        "claim_index": 1,
    }
    assert claim_done[0].state["claim"] == {
        "raw_id": raw_id,
        "supplier_id": _SUPPLIER_ID,
        "claim_index": 1,
    }
    connection = _TICK._connection(data_dir)
    try:
        assert raw_pool_db.count_claims(connection, raw_id) == 1
        binding = raw_pool_db.get_claim_binding(
            connection,
            profile_id=profile_id,
            variant_id="photo",
            item_key="item-1",
        )
    finally:
        connection.close()
    assert binding is not None
    assert binding.raw_id == raw_id
    assert binding.claim_index == 1
    assert [item.step_id for item in _items(data_dir, "queued")] == ["check"]
    assert not list((data_dir / "content").rglob("*"))

    assert run_recipe_step("check") == "done"
    check_done = [item for item in _items(data_dir, "done") if item.step_id == "check"]
    assert len(check_done) == 1
    assert check_done[0].outputs["media"] == str(raw_media.resolve())
    assert check_done[0].outputs["kind"] == "image"
    assert check_done[0].outputs["width"] == 1080
    assert check_done[0].outputs["height"] == 1080
    assert check_done[0].outputs["bytes"] == len(png)
    assert len(check_spy.calls) == 1
    assert [item.step_id for item in _items(data_dir, "queued")] == ["materialize"]

    assert run_recipe_step("materialize") == "done"
    materialize_done = [item for item in _items(data_dir, "done") if item.step_id == "materialize"]
    assert len(materialize_done) == 1
    materialized = _media_path(data_dir)
    assert materialized.is_file()
    assert materialize_done[0].outputs == {
        "media": str(materialized.resolve()),
        "kind": "image",
    }
    assert raw_snapshot() == raw_before
    assert [item.step_id for item in _items(data_dir, "queued")] == ["clef"]

    assert run_recipe_step("clef") == "done"
    assert [item.step_id for item in _items(data_dir, "queued")] == ["signature"]
    assert run_recipe_step("signature") == "done"
    assert [item.step_id for item in _items(data_dir, "queued")] == ["sidecar"]
    assert run_recipe_step("sidecar") == "done"
    assert raw_snapshot() == raw_before
    assert not raw_media.with_suffix(".json").exists()
    assert [item.step_id for item in _items(data_dir, "queued")] == ["publish"]
    assert run_recipe_step("publish") == "done"
    assert raw_snapshot() == raw_before
    assert _items(data_dir, "queued") == []
    assert _items(data_dir, "failed") == []

    sidecar = materialized.with_suffix(".json")
    assert sidecar.is_file()
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {
        "type": "photo",
        "language": "ru",
        "text": "caption",
    }
    destination = _published_photo(data_dir)
    assert destination.read_bytes() == materialized.read_bytes()
    expected_pixels = Image.open(io.BytesIO(png)).convert("RGB").tobytes()
    assert Image.open(destination).convert("RGB").tobytes() == expected_pixels
    assert json.loads(destination.with_suffix(".json").read_text(encoding="utf-8")) == {
        "type": "photo",
        "language": "ru",
        "text": "caption",
    }
    relative = f"content/dating/ru/{_PHOTO_NAME}"
    connection = _TICK._connection(data_dir)
    try:
        manifest_rows = connection.execute(
            "SELECT path, profile_id, profile_type, method, theme, language, content_type, origin "
            "FROM content_manifest"
        ).fetchall()
        stock_rows = connection.execute(
            "SELECT path, niche, language, content_type, profile_id FROM stock_items"
        ).fetchall()
    finally:
        connection.close()
    assert [tuple(row) for row in manifest_rows] == [
        (
            relative,
            profile_id,
            "posts",
            "programmatic",
            "dating",
            "ru",
            "photo",
            "generation",
        )
    ]
    assert [tuple(row) for row in stock_rows] == [(relative, "dating", "ru", "photo", profile_id)]
    assert sorted(item.step_id for item in _items(data_dir, "done")) == sorted(_PROFILE_STEP_IDS)
    assert sorted(item.step_id for item in _supplier_items(data_dir, "done")) == sorted(
        _SUPPLIER_STEP_IDS
    )

    seed_catalog(data_dir, themes=(), languages=("ru",), targets={"ru": 150})
    get_settings.cache_clear()
    client = TestClient(create_app())
    response = client.post(
        "/api/v1/content/deliveries",
        json={
            "count": 1,
            "request_id": str(uuid4()),
            "language": "ru",
            "profile": "dating/profile_1",
            "type": "photo",
        },
        headers={"Authorization": "Bearer delivery-secret"},
    )
    assert response.status_code == 200, response.text
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["001.png", "001.json"]
        assert archive.read("001.png") == materialized.read_bytes()
        assert json.loads(archive.read("001.json"))["text"] == "caption"


def test_transient_retry_at_comfy_boundary(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del monkeypatch
    _setup_recipe(data_dir)
    _seed_done_step(data_dir, "server", {"server": dict(_GEN._SERVER)})
    _enqueue_supplier(data_dir, step_id="comfy", inputs={"server": dict(_GEN._SERVER)})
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
    _GEN._seed_journal(data_dir, status="ready")
    comfy = _GEN._FakeComfy(
        submit_errors=[
            _GEN.ComfyError("ComfyUI: ошибка HTTP 503"),
            _GEN.ComfyError("ComfyUI: ошибка HTTP 503"),
            _GEN.ComfyError("ComfyUI: ошибка HTTP 503"),
        ],
        auto_history=False,
        payload=b"\x89PNG\r\n\x1a\ncomplete",
    )
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    registry = _GEN._registry(data_dir, provider, journal, comfy)
    for name in ("claim", "stash", "overlay", "clef", "llm", "check", "sidecar", "publish"):
        registry.register(name, lambda name=name: _full_registry_cube(name))
    connection = _TICK._connection(data_dir)
    try:
        first = run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=True,
            step="comfy",
            registry=registry,
            now=_NOW,
            tracker=_GEN.PassServerTracker(
                provider=provider, journal=journal, sleep=lambda _s: None
            ),
        )
    finally:
        connection.close()
    assert first.code() == "retry"
    assert comfy.submitted == []
    queued = [item for item in _supplier_items(data_dir, "queued") if item.step_id == "comfy"]
    assert len(queued) == 1 and queued[0].reason
    assert "attempt" not in queued[0].state
    assert _supplier_items(data_dir, "failed") == []
    assert provider.destroyed == ["c1"]

    live2 = dict(live, id="c2", public_ipaddr="5.6.7.8")
    provider.instances["c2"] = live2
    provider.instances.pop("c1", None)
    _GEN._seed_journal(data_dir, server_id="s2", contract_id="c2", status="ready")
    server_link = {"contract_id": "c2", "ip": "5.6.7.8", "port": 40000}
    connection = _TICK._connection(data_dir)
    try:
        connection.execute(
            "UPDATE production_items SET inputs = ?, state = ? "
            "WHERE profile_id = ? AND variant_id = ? AND item_key = ? AND step_id = ?",
            (
                json.dumps({"server": server_link}),
                json.dumps({"server": server_link}),
                _SUPPLIER_OWNER,
                "photo",
                "item-1",
                "comfy",
            ),
        )
        connection.execute(
            "UPDATE production_items SET outputs = ? "
            "WHERE profile_id = ? AND variant_id = ? AND item_key = ? AND step_id = ?",
            (
                json.dumps({"server": server_link}),
                _SUPPLIER_OWNER,
                "photo",
                "item-1",
                "server",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    comfy.histories["p1"] = {
        "outputs": {
            "9": {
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
    connection = _TICK._connection(data_dir)
    try:
        second = run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=True,
            step="comfy",
            registry=registry,
            now=_NOW,
            tracker=_GEN.PassServerTracker(
                provider=provider, journal=journal, sleep=lambda _s: None
            ),
        )
    finally:
        connection.close()
    assert second.code() == "done"
    assert len(comfy.submitted) == 1
    assert len([item for item in _supplier_items(data_dir) if item.step_id == "comfy"]) == 1
    assert _supplier_items(data_dir, "failed") == []
    assert [item.step_id for item in _supplier_items(data_dir, "queued")] == ["download"]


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

    def destroy_instance(self, contract_id: str) -> bool:
        destroyed = self._inner.destroy_instance(contract_id)
        if destroyed and contract_id not in self._inner.instances:
            self._events.append("destroy_verified")
        return destroyed

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def test_h3_recipe_server_lifecycle_journal_order(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_recipe(data_dir)
    _enqueue_supplier(data_dir, step_id="server")
    events: list[str] = []
    provider = _LifecycleProvider(_GEN._Provider(), events)
    comfy = _GEN._FakeComfy()
    journal = _LifecycleJournal(_GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME), events)
    registry = _GEN._registry(data_dir, provider, journal, comfy)
    for name in ("claim", "stash", "overlay", "clef", "llm", "check", "sidecar", "publish"):
        registry.register(name, lambda name=name: _ok_cube(name))
    tracker = _GEN.PassServerTracker(provider=provider, journal=journal, sleep=lambda _s: None)
    connection = _TICK._connection(data_dir)
    try:
        report = run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=True,
            supplier=_SUPPLIER_ID,
            step="server",
            registry=registry,
            now=_NOW,
            tracker=tracker,
        )
    finally:
        connection.close()

    assert report.code() == "done"
    assert events == [
        "renting",
        "create",
        "bind",
        "ready",
        "destroying",
        "destroy_verified",
        "destroyed",
    ]
    assert provider.created and provider.created[0]["label"] == "content-factory-generator"
    assert provider.destroyed == ["c1"]
    assert provider.instances == {}
    row = _GEN._journal_by_contract(data_dir, "c1")
    assert row.status == "destroyed"
    done = _supplier_items(data_dir, "done")
    assert len(done) == 1
    assert done[0].step_id == "server"


def test_h3_recipe_destroy_failure_keeps_server_destroying(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_recipe(data_dir)
    _enqueue_supplier(data_dir, step_id="server")
    events: list[str] = []
    provider = _LifecycleProvider(_GEN._Provider(fail_destroy=True), events)
    comfy = _GEN._FakeComfy()
    journal = _LifecycleJournal(_GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME), events)
    tracker = _GEN.PassServerTracker(provider=provider, journal=journal, sleep=lambda _s: None)
    registry = _GEN._registry(data_dir, provider, journal, comfy)
    for name in ("claim", "stash", "overlay", "clef", "llm", "check", "sidecar", "publish"):
        registry.register(name, lambda name=name: _ok_cube(name))
    connection = _TICK._connection(data_dir)
    try:
        report = run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=True,
            supplier=_SUPPLIER_ID,
            step="server",
            registry=registry,
            now=_NOW,
            tracker=tracker,
        )
    finally:
        connection.close()

    assert report.code() == "done"
    assert events[:5] == ["renting", "create", "bind", "ready", "destroying"]
    assert "destroy_verified" not in events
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
    media = _media_path(data_dir)
    media.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1080, 1080), (1, 2, 3)).save(media, format="PNG")
    clef_transport = _ClefTransport([{"sharp": 0.9, "anatomy": 0.1}])
    rejected = _clef_cube(clef_transport)
    llm_transport = _LlmTransport([json.dumps({"text": "should not run"})])
    llm = _llm_cube(llm_transport)
    local = _SpyCube(CheckCube())
    sidecar_cube = _SpyCube(SidecarCube())
    publish_cube = _SpyCube(PublishCube())

    code = _run_step(
        data_dir,
        profile_id,
        "clef",
        monkeypatch,
        overrides=(rejected, llm, local, sidecar_cube, publish_cube),
    )
    assert code in {"partial", "rejected"}, [
        (item.step_id, item.status, item.reason) for item in _items(data_dir)
    ]
    assert len(clef_transport.calls) == 1
    assert llm_transport.payloads == []
    items = _items(data_dir, "rejected")
    assert len(items) == 1
    assert items[0].reason and "sharp" in items[0].reason and "0.7" in items[0].reason
    connection = _TICK._connection(data_dir)
    try:
        journal = list_journal(connection, profile_id, step_id="clef", limit=20)
    finally:
        connection.close()
    assert any(
        entry.event == "rejected" and entry.reason and "sharp" in entry.reason for entry in journal
    )
    later_steps = {"clef", "signature", "sidecar", "publish"}
    assert [item for item in _items(data_dir, "done") if item.step_id in later_steps] == []
    assert len(_items(data_dir)) == 4
    assert local.calls == []
    assert sidecar_cube.calls == []
    assert publish_cube.calls == []
    assert not (data_dir / "content").exists() or not list((data_dir / "content").rglob("*"))
    assert not media.with_suffix(".json").exists()

    assert _run_step(
        data_dir,
        profile_id,
        "signature",
        monkeypatch,
        overrides=(llm, local, sidecar_cube, publish_cube),
    ) in {"idle", "done"}
    assert llm_transport.payloads == []
    assert local.calls == []
    assert sidecar_cube.calls == []
    assert publish_cube.calls == []
    assert not list((data_dir / "work").rglob("*sidecar*"))
    assert [item.step_id for item in _items(data_dir, "queued")] == []


@pytest.mark.parametrize(
    "first_answer",
    [
        httpx.ReadTimeout("timeout"),
        "not json",
        json.dumps({"wrong": 1}),
    ],
)
def test_transient_retry_keeps_item_queued_then_succeeds_without_duplicates(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_answer: Any,
) -> None:
    profile_id = _setup_recipe(data_dir)
    _seed_to_step(data_dir, profile_id, "signature", monkeypatch)
    media = _media_path(data_dir)
    media.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1080, 1080), (1, 2, 3)).save(media, format="PNG")
    transport = _LlmTransport([first_answer, json.dumps({"text": "caption"})])
    cube = _llm_cube(transport)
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
    assert queued[0].reason
    assert "attempt" not in queued[0].state
    assert _items(data_dir, "failed") == []
    second = _run_step(
        data_dir,
        profile_id,
        "signature",
        monkeypatch,
        overrides=(cube,),
    )
    assert second == "done"
    done = [item for item in _items(data_dir, "done") if item.step_id == "signature"]
    assert len(done) == 1
    assert done[0].outputs["data"] == {"text": "caption"}
    assert len(transport.payloads) == 2
    assert [item.step_id for item in _items(data_dir, "queued")] == ["sidecar"]
    assert _items(data_dir, "failed") == []
    assert len([item for item in _items(data_dir) if item.step_id == "signature"]) == 1
    assert len(list(media.parent.iterdir())) == 1


def test_transient_retry_at_clef_boundary(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_id = _setup_recipe(data_dir)
    _seed_to_step(data_dir, profile_id, "clef", monkeypatch)
    media = _media_path(data_dir)
    media.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1080, 1080), (1, 2, 3)).save(media, format="PNG")
    transport = _ClefTransport([httpx.ReadTimeout("timeout"), {"sharp": 0.1, "anatomy": 0.2}])
    cube = _clef_cube(transport)
    first = _run_step(data_dir, profile_id, "clef", monkeypatch, overrides=(cube,))
    assert first == "retry"
    queued = [item for item in _items(data_dir, "queued") if item.step_id == "clef"]
    assert len(queued) == 1 and queued[0].reason
    assert "attempt" not in queued[0].state
    assert _items(data_dir, "failed") == []
    second = _run_step(data_dir, profile_id, "clef", monkeypatch, overrides=(cube,))
    assert second == "done"
    assert len(transport.calls) == 2
    assert len([item for item in _items(data_dir) if item.step_id == "clef"]) == 1
    assert [item.step_id for item in _items(data_dir, "queued")] == ["signature"]
    assert _items(data_dir, "failed") == []


def test_check_sidecar_publish_and_photo_delivery(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_id = _setup_recipe(data_dir)
    _seed_to_step(data_dir, profile_id, "check", monkeypatch)
    photo = _media_path(data_dir)
    photo.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1080, 1080), (10, 20, 30)).save(photo, format="PNG")
    registry = _full_registry()

    def run_local(step: str) -> str:
        monkeypatch.setattr(_TICK.local_module, "default_registry", lambda: registry)
        monkeypatch.setattr(_TICK.llm_module, "default_registry", lambda: registry)
        if _CUBE_TYPES[_STEP_CUBES[step]] is WorkType.LLM:
            return str(
                _TICK.llm_module.llm_tick.fn(scheduled_tick=True, profile=profile_id, step=step)
            )
        return str(
            _TICK.local_module.local_tick.fn(scheduled_tick=True, profile=profile_id, step=step)
        )

    assert run_local("check") == "done"
    assert [item.step_id for item in _items(data_dir, "queued")] == ["materialize"]
    assert run_local("materialize") == "done"
    assert [item.step_id for item in _items(data_dir, "queued")] == ["clef"]
    assert run_local("clef") == "done"
    assert [item.step_id for item in _items(data_dir, "queued")] == ["signature"]
    assert run_local("signature") == "done"
    sidecar = photo.with_suffix(".json")
    assert not sidecar.exists()
    assert [item.step_id for item in _items(data_dir, "queued")] == ["sidecar"]
    assert run_local("sidecar") == "done"
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {
        "type": "photo",
        "language": "ru",
        "text": "caption",
    }
    assert [item.step_id for item in _items(data_dir, "queued")] == ["publish"]
    assert run_local("publish") == "done"
    destination = _published_photo(data_dir)
    destination_sidecar = destination.with_suffix(".json")
    assert destination.read_bytes() == photo.read_bytes()
    assert json.loads(destination_sidecar.read_text(encoding="utf-8")) == {
        "type": "photo",
        "language": "ru",
        "text": "caption",
    }
    assert [item.step_id for item in _items(data_dir, "done")][:2] == [
        "publish",
        "sidecar",
    ]
    assert not [path for path in destination.parent.iterdir() if "tmp" in path.name]

    steps = {
        step["id"]: step
        for step in yaml.safe_load((_FIXTURES / "profile.yaml").read_text(encoding="utf-8"))[
            "recipe"
        ]["variants"]["photo"]["steps"]
    }
    context = CubeContext(data_dir=data_dir, work_dir=photo.parent)
    item = CubeItem(key="item-1", inputs={"media": str(photo), "sidecar": str(sidecar)})
    published = PublishCube().run([item], steps["publish"]["config"], context=context).outcomes[0]
    assert published.status is CubeOutcomeStatus.OK
    original_sidecar = destination_sidecar.read_bytes()
    sidecar.write_text(
        json.dumps({"type": "photo", "language": "ru", "text": "other"}),
        encoding="utf-8",
    )
    collision = PublishCube().run([item], steps["publish"]["config"], context=context).outcomes[0]
    assert collision.status is CubeOutcomeStatus.FAILED
    assert destination_sidecar.read_bytes() == original_sidecar
    sidecar.write_text(
        json.dumps({"type": "photo", "language": "ru", "text": "caption"}),
        encoding="utf-8",
    )

    stray = destination.parent / "stray.txt"
    stray.write_bytes(b"not registered")
    orphan = destination.parent / "orphan.json"
    orphan.write_text(json.dumps({"text": "orphan"}), encoding="utf-8")
    unknown = destination.parent / "unknown.bin"
    unknown.write_bytes(b"unknown")
    other_language = data_dir / "content" / "dating" / "en" / "dating_profile_1_post_001.jpg"
    other_language.parent.mkdir(parents=True, exist_ok=True)
    other_language.write_bytes(b"other-photo")
    other_language.with_suffix(".json").write_text(
        json.dumps({"type": "photo", "language": "en", "text": "other"}),
        encoding="utf-8",
    )
    listed = stock_files(
        data_dir / "content", data_dir / "profiles", content_type=ContentType.PHOTO
    )
    assert sorted(
        (entry.niche, entry.language, entry.path.name, entry.profile_id) for entry in listed
    ) == sorted(
        [
            ("dating", "ru", destination.name, "dating/profile_1"),
            ("dating", "en", other_language.name, "dating/profile_1"),
        ]
    )
    matching = [
        entry
        for entry in listed
        if entry.profile_id == "dating/profile_1"
        and entry.language == "ru"
        and entry.niche == "dating"
    ]
    assert [entry.path for entry in matching] == [destination]
    assert all(entry.path not in {stray, orphan, unknown} for entry in listed)

    seed_catalog(data_dir, themes=(), languages=("ru",), targets={"ru": 150})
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
    rejected = client.post(
        "/api/v1/content/deliveries",
        json={"count": 1, "request_id": str(uuid4()), "language": "ru", "type": "photo"},
        headers=headers,
    )
    assert rejected.status_code == 422
    assert general_photo.is_file()
