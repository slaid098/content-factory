"""Hermetic H3 video supplier: encode then sample on one 5090 server.

The recipe under test is a fixture only: no Vast.ai account, ComfyUI server
or GPU is contacted. Rental, ComfyUI history and downloads are injected.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from content_factory.config.settings import GeneratorSettings, get_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import production_items as queue
from content_factory.db import raw_pool as raw_pool_db
from content_factory.db.item_queries import list_items
from content_factory.db.steps import upsert_settings
from content_factory.exceptions import SupplierError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcomeStatus,
    WorkType,
)
from content_factory.schemas.steps.settings import StepMode, StepSettings
from content_factory.services.cubes import (
    ClaimCube,
    ComfyCube,
    DownloadCube,
    ItemStatePort,
    ServerCube,
    StashCube,
    plan_variants,
)
from content_factory.services.cubes.patch import PatchCube
from content_factory.services.cubes.server_tracker import PassServerTracker
from content_factory.services.steps.generate_tick import run_generate_tick
from content_factory.services.steps.supplier_tick import run_supplier_tick
from content_factory.services.suppliers import get_supplier, run_supplier_refill
from content_factory.services.suppliers.registry import supplier_owner_id

_FIXTURES = Path(__file__).parent / "fixtures" / "h3_video"
_SUPPLIER_ID = "h3_video"
_SUPPLIER_OWNER = supplier_owner_id(_SUPPLIER_ID)
_SUPPLIER_DIR = _FIXTURES / "suppliers" / _SUPPLIER_ID
_ENCODE_GRAPH = _SUPPLIER_DIR / "h3_video_encode_graph.json"
_SAMPLE_GRAPH = _SUPPLIER_DIR / "h3_video_sample_graph.json"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
_NOW_TEXT = _NOW.isoformat()
_CONFIG = GeneratorConfig(target=4, refill_at=1)
_VARIANTS = ("shy", "attractive", "coquette", "home")
_STEP_IDS = ("server", "patch", "comfy", "download", "stash")
_PROMPTS = {
    "shy": (
        "A 30-year-old Slavic woman with an hourglass figure, natural posture and a shy "
        "demeanor, set against a clearly visible realistic everyday background in Russia "
        "or the CIS."
    ),
    "attractive": (
        "A 30-year-old Slavic woman with an attractive figure, natural posture and a shy "
        "demeanor, set against a clearly visible realistic everyday background in Russia "
        "or the CIS."
    ),
    "coquette": (
        "A 30-year-old Russian woman with Slavic facial features and an hourglass figure, "
        "set against a realistic everyday background in Russia or the CIS. She behaves "
        "coquettishly, looks into the camera, gets shy and smiles."
    ),
    "home": (
        "A 30-year-old Slavic woman with an attractive figure, natural posture and a shy "
        "demeanor, at home in a clearly visible realistic everyday home interior in "
        "Russia or the CIS."
    ),
}
_PROMPT_TO_VARIANT = {prompt: name for name, prompt in _PROMPTS.items()}
_PAYLOADS = {name: f"h3-video-{name}".encode() for name in _VARIANTS}


def _load_module(name: str, filename: str) -> Any:
    """Load a sibling test module for its fakes and flow helpers."""
    path = Path(__file__).parent / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_GEN = _load_module("_h3_video_generate_tick", "test_generate_tick.py")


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
    monkeypatch.setenv("GENERATOR_OUTPUT_DIR", str(tmp_path / "generated"))
    get_settings.cache_clear()
    app_data_before = _app_data_snapshot(_REPO_ROOT / "app_data")
    yield
    get_settings.cache_clear()
    assert _app_data_snapshot(_REPO_ROOT / "app_data") == app_data_before


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path


def _connection(data_dir: Path) -> Any:
    return _GEN._connection(data_dir)


def _settings(
    step: str,
    *,
    mode: StepMode = StepMode.AUTO,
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


def _persist_settings(data_dir: Path, settings: StepSettings) -> None:
    connection = _connection(data_dir)
    try:
        upsert_settings(connection, settings, _NOW_TEXT)
        connection.commit()
    finally:
        connection.close()


def _setup_supplier(data_dir: Path) -> Any:
    supplier_dir = data_dir / "suppliers" / _SUPPLIER_ID
    supplier_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(_SUPPLIER_DIR, supplier_dir)
    supplier = get_supplier(data_dir, _SUPPLIER_ID)
    for step in _STEP_IDS:
        _persist_settings(data_dir, _settings(step))
    return supplier


def _supplier_items(data_dir: Path, status: str | None = None) -> list[Any]:
    connection = _connection(data_dir)
    try:
        return list_items(connection, _SUPPLIER_OWNER, status=status)
    finally:
        connection.close()


def _enqueue_step(
    data_dir: Path,
    variant: str,
    step: str,
    *,
    key: str = "item-1",
    inputs: Mapping[str, Any] | None = None,
    state: Mapping[str, Any] | None = None,
) -> None:
    connection = _connection(data_dir)
    try:
        queue.enqueue(
            connection,
            profile_id=_SUPPLIER_OWNER,
            variant_id=variant,
            item_key=key,
            step_id=step,
            inputs=dict(inputs or {}),
            state=dict(state) if state is not None else None,
            now=_NOW,
        )
        connection.commit()
    finally:
        connection.close()


def _seed_done_step(
    data_dir: Path,
    variant: str,
    step: str,
    outputs: Mapping[str, Any],
    *,
    key: str = "item-1",
    state: Mapping[str, Any] | None = None,
) -> None:
    connection = _connection(data_dir)
    try:
        queue.enqueue(
            connection,
            profile_id=_SUPPLIER_OWNER,
            variant_id=variant,
            item_key=key,
            step_id=step,
            inputs={},
            state=dict(state) if state is not None else None,
            now=_NOW,
        )
        claimed = queue.claim(
            connection,
            profile_id=_SUPPLIER_OWNER,
            owner="seed",
            now=_NOW,
            limit=1,
            variant_id=variant,
            step_id=step,
        )
        assert len(claimed) == 1
        assert queue.mark_ok(
            connection,
            profile_id=_SUPPLIER_OWNER,
            variant_id=variant,
            item_key=key,
            step_id=step,
            owner="seed",
            now=_NOW,
            outputs=dict(outputs),
        )
        connection.commit()
    finally:
        connection.close()


def _server_link() -> dict[str, Any]:
    return {
        "contract_id": "c1",
        "ip": "1.2.3.4",
        "port": 40000,
        "gpu": "RTX 5090",
        "image": "img",
    }


def _patched_document(variant: str) -> dict[str, Any]:
    """Return the encode graph patched with the exact prompt of *variant*."""
    graph = json.loads(_ENCODE_GRAPH.read_text(encoding="utf-8"))["graph"]
    graph["2"]["inputs"]["prompt"] = _PROMPTS[variant]
    return graph


def _live_instance() -> dict[str, Any]:
    return {
        "id": "c1",
        "public_ipaddr": "1.2.3.4",
        "ports": {"8188/tcp": [{"HostPort": "40000"}]},
        "gpu_name": "RTX 5090",
        "image_uuid": "img",
        "label": "content-factory-generator",
        "start_date": 1_700_000_000.0,
    }


class _H3Comfy(_GEN._FakeComfy):
    """ComfyUI port answering encode and sample stages per variant."""

    def __init__(self) -> None:
        super().__init__(auto_history=False)
        self.pending: str | None = None

    def submit(self, graph: dict[str, Any]) -> str:
        prompt_id = super().submit(graph)
        classes = {node.get("class_type") for node in graph.values()}
        if "MiniMaxH3ImageToVideo" in classes:
            node = graph["2"]
            self.pending = _PROMPT_TO_VARIANT[node["inputs"]["prompt"]]
            self.histories[prompt_id] = {
                "outputs": {
                    "4": {"conditioning": [{"filename": "h3venc_01.safetensors"}]},
                    "5": {"latent": [{"filename": "h3vlatent_544x960.latent"}]},
                }
            }
        else:
            variant = self.pending
            assert variant is not None
            self.pending = None
            self.histories[prompt_id] = {
                "outputs": {
                    "15": {
                        "images": [
                            {
                                "filename": f"h3v_{variant}_00001_.mp4",
                                "subfolder": "",
                                "type": "output",
                            }
                        ]
                    }
                }
            }
        return prompt_id

    def download(self, output: Any) -> bytes:
        self.downloads.append(output)
        variant = Path(output.filename).stem.split("_")[1]
        return _PAYLOADS[variant]


class _RecordingProvider(_GEN._Provider):
    """In-memory Vast.ai account recording offer queries."""

    def __init__(self) -> None:
        super().__init__()
        self.queries: list[dict[str, Any]] = []

    def search_offers(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        self.queries.append(dict(query))
        return super().search_offers(query)


class _JumpClock:
    """Monotonic clock that jumps past the readiness deadline at once."""

    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        self.value += 31.0
        return self.value


def _registry(data_dir: Path, provider: Any, journal: Any, comfy: Any) -> Any:
    registry = _GEN._registry(data_dir, provider, journal, comfy)
    registry.register("patch", lambda: PatchCube())
    registry.register("claim", lambda: ClaimCube())
    registry.register("stash", lambda: StashCube())
    return registry


def _run_local(data_dir: Path, registry: Any, step: str) -> Any:
    connection = _connection(data_dir)
    try:
        return run_supplier_tick(
            connection,
            data_dir=data_dir,
            work_type=WorkType.LOCAL,
            config=_CONFIG,
            scheduled=False,
            supplier=_SUPPLIER_ID,
            step=step,
            registry=registry,
            now=_NOW,
        )
    finally:
        connection.close()


def _run_generate(
    data_dir: Path,
    registry: Any,
    provider: Any,
    journal: Any,
    *,
    step: str | None = None,
) -> Any:
    connection = _connection(data_dir)
    try:
        return run_generate_tick(
            connection,
            data_dir=data_dir,
            config=_CONFIG,
            scheduled=False,
            supplier=_SUPPLIER_ID,
            step=step,
            registry=registry,
            now=_NOW,
            tracker=PassServerTracker(provider=provider, journal=journal, sleep=lambda _s: None),
        )
    finally:
        connection.close()


def _graph_edges(graph: Mapping[str, Any]) -> dict[str, set[str]]:
    edges: dict[str, set[str]] = {node_id: set() for node_id in graph}
    for node_id, node in graph.items():
        for value in node["inputs"].values():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str):
                assert value[0] in graph, (node_id, value)
                edges[node_id].add(value[0])
    return edges


def _assert_acyclic(edges: Mapping[str, set[str]]) -> None:
    def visit(node: str, path: set[str]) -> None:
        assert node not in path, f"cycle in graph at {node}"
        for target in edges[node]:
            visit(target, path | {node})

    for node_id in edges:
        visit(node_id, set())


def _walk_mapping(value: Any) -> Iterator[Any]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield key
            yield from _walk_mapping(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_mapping(item)


def _submitted(comfy: Any, class_type: str) -> list[dict[str, Any]]:
    return [
        graph
        for graph in comfy.submitted
        if any(node.get("class_type") == class_type for node in graph.values())
    ]


def test_h3_video_fixture_contract_and_clean_data(data_dir: Path) -> None:
    app_data = _REPO_ROOT / "app_data"
    app_data_before = _app_data_snapshot(app_data)

    files = sorted(path for path in _FIXTURES.rglob("*") if path.is_file())
    assert files
    for path in files:
        assert path.suffix in {".json", ".yaml"}, path
        assert path.stat().st_size < 64 * 1024, path
        text = path.read_text(encoding="utf-8")
        lowered = text.lower()
        for marker in ("/tmp", "instance_id", "billing", "vast_api", "api_key"):
            assert marker not in lowered, path
        if path.suffix == ".json":
            json.loads(text)

    raw_supplier = yaml.safe_load((_SUPPLIER_DIR / "supplier.yaml").read_text(encoding="utf-8"))
    assert raw_supplier["target"] >= 1
    assert 0 <= raw_supplier["refill_at"] < raw_supplier["target"]
    keys = set(_walk_mapping(raw_supplier))
    for legacy in ("content_id", "engine_profile", "generator", "production"):
        assert legacy not in keys
    raw_variants = raw_supplier["recipe"]["variants"]
    assert list(raw_variants) == list(_VARIANTS)
    for name in _VARIANTS:
        steps = raw_variants[name]["steps"]
        assert [step["cube"] for step in steps] == list(_STEP_IDS)
        server = steps[0]["config"]["profile"]
        assert server["gpu"] == "RTX 5090"
        assert 0 < server["max_cost"] <= 2
        assert steps[1]["config"]["rules"][0]["value"] == _PROMPTS[name]
        stash = steps[-1]["config"]
        assert stash == {
            "supplier_id": _SUPPLIER_ID,
            "type": "video",
            "meta": {"prompt_key": name},
        }

    encode = json.loads(_ENCODE_GRAPH.read_text(encoding="utf-8"))
    sample = json.loads(_SAMPLE_GRAPH.read_text(encoding="utf-8"))
    assert encode["roles"] == {
        "conditioning": "2",
        "conditioning_output": "4",
        "latent_output": "5",
    }
    assert encode["graph"]["1"]["class_type"] == "CLIPLoader"
    assert encode["graph"]["1"]["inputs"]["type"] == "minimax"
    assert encode["graph"]["1"]["inputs"]["clip_name"] == (
        "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
    )
    encode_node = encode["graph"]["2"]
    assert encode_node["class_type"] == "MiniMaxH3ImageToVideo"
    assert encode_node["inputs"]["width"] == 544
    assert encode_node["inputs"]["height"] == 960
    assert 108 <= encode_node["inputs"]["length"] <= 132
    assert encode["graph"]["4"]["class_type"] == "SaveConditioning"
    assert encode["graph"]["4"]["inputs"]["conditioning"] == ["2", 0]
    assert encode["graph"]["5"]["class_type"] == "SaveLatent"
    assert encode["graph"]["5"]["inputs"]["samples"] == ["2", 1]
    _assert_acyclic(_graph_edges(encode["graph"]))

    classes = {node["class_type"] for node in sample.values()}
    assert {
        "UNETLoader",
        "LoraLoaderModelOnly",
        "ConditioningLoader",
        "VAELoader",
        "LoadLatent",
        "BasicGuider",
        "RandomNoise",
        "KSamplerSelect",
        "BasicScheduler",
        "SamplerCustomAdvanced",
        "VAEDecode",
        "ImageCrop",
        "ImageScale",
        "CreateVideo",
        "SaveVideo",
    } <= classes
    assert sample["1"]["inputs"]["unet_name"] == (
        "minimax_h3_fl2va_pruned_int8_convrot.safetensors"
    )
    assert sample["5"]["inputs"]["latent"] == "h3vlatent_544x960.latent"
    assert sample["7"]["inputs"]["noise_seed"] == 60001
    assert sample["8"]["inputs"]["sampler_name"] == "res_multistep"
    assert sample["9"]["inputs"]["scheduler"] == "simple"
    assert sample["9"]["inputs"]["steps"] == 8
    assert sample["10"]["inputs"]["latent_image"] == ["5", 0]
    assert sample["12"]["class_type"] == "ImageCrop"
    assert sample["12"]["inputs"]["width"] == 540
    assert sample["12"]["inputs"]["height"] == 960
    assert sample["12"]["inputs"]["x"] == 2
    assert sample["12"]["inputs"]["y"] == 0
    assert sample["13"]["inputs"]["upscale_method"] == "lanczos"
    assert sample["13"]["inputs"]["width"] == 1080
    assert sample["13"]["inputs"]["height"] == 1920
    assert sample["13"]["inputs"]["crop"] == "disabled"
    assert sample["14"]["inputs"]["fps"] == 24.0
    assert sample["15"]["inputs"]["format"] == {
        "format": "mp4",
        "codec": {"codec": "h264"},
    }
    _assert_acyclic(_graph_edges(sample))

    supplier_dir = data_dir / "suppliers" / _SUPPLIER_ID
    supplier_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(_SUPPLIER_DIR, supplier_dir)
    supplier = get_supplier(data_dir, _SUPPLIER_ID)
    assert set(supplier.variants) == set(_VARIANTS)
    variants = tuple(supplier.variants[name] for name in _VARIANTS)
    plans = plan_variants(variants)
    context = CubeContext(data_dir=data_dir, work_dir=supplier.directory)
    for name, plan in zip(_VARIANTS, plans, strict=True):
        assert [step.id for step in plan.steps] == list(_STEP_IDS)
        steps = {step.id: step for step in plan.steps}
        document = steps["patch"].inputs["document"]
        assert document["graph"]["2"]["inputs"]["prompt"] == ""
        patched_result = PatchCube().run(
            [CubeItem(key="item-1", inputs={"document": document})],
            steps["patch"].config,
            context=context,
        )
        patched = patched_result.outcomes[0].outputs["document"]
        assert patched["2"]["inputs"]["prompt"] == _PROMPTS[name]
        assert patched["2"]["inputs"]["width"] == 544
        assert patched["2"]["inputs"]["height"] == 960
        assert patched["2"]["inputs"]["length"] == encode_node["inputs"]["length"]
        assert patched["4"]["inputs"]["filename_prefix"] == "h3venc_01"
        assert patched["5"]["inputs"]["filename_prefix"] == "h3vlatent_544x960"
        stages = steps["comfy"].config["stages"]
        assert stages[0]["graph_input"] == "document"
        assert stages[0]["outputs"] == {}
        assert stages[1]["graph"] == sample
        assert stages[1]["outputs"] == {"video": "15"}
        assert steps["comfy"].inputs == {
            "server": {"$step": "server", "output": "server"},
            "document": {"$step": "patch", "output": "document"},
        }
        assert steps["download"].inputs == {
            "outputs": {"$step": "comfy", "output": "outputs"},
        }
        assert steps["download"].config == {"outputs": {"video": f"h3_video_{name}.mp4"}}
        assert steps["stash"].inputs == {"media": f"h3_video_{name}.mp4"}
        assert steps["stash"].config == {
            "supplier_id": _SUPPLIER_ID,
            "type": "video",
            "meta": {"prompt_key": name},
        }

    real_cubes = {
        "server": ServerCube(
            _GEN._settings(data_dir),
            provider=_GEN._Provider(),
            journal=_GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME),
            transport=_GEN._FakeComfy(),
            sleep=lambda _seconds: None,
        ),
        "patch": PatchCube(),
        "comfy": ComfyCube(
            _GEN._settings(data_dir),
            provider=_GEN._Provider(),
            journal=_GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME),
            transport=_GEN._FakeComfy(),
            sleep=lambda _seconds: None,
        ),
        "download": DownloadCube(
            _GEN._settings(data_dir),
            provider=_GEN._Provider(),
            journal=_GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME),
            transport=_GEN._FakeComfy(),
        ),
        "stash": StashCube(),
    }
    for plan in plans:
        for step in plan.steps:
            result = real_cubes[step.cube].run([], step.config, context=context)
            assert result.outcomes == ()

    assert _app_data_snapshot(app_data) == app_data_before
    if app_data_before is None:
        assert not app_data.exists()


def test_h3_video_full_chain_stashes_four_variants(
    data_dir: Path,
) -> None:
    supplier = _setup_supplier(data_dir)
    link = _server_link()
    for name in _VARIANTS:
        _seed_done_step(
            data_dir,
            name,
            "server",
            {"server": dict(link)},
            state={"server": dict(link)},
        )
        _enqueue_step(data_dir, name, "patch")
    provider = _GEN._Provider(instances={"c1": _live_instance()})
    _GEN._seed_journal(data_dir, status="ready")
    comfy = _H3Comfy()
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    registry = _registry(data_dir, provider, journal, comfy)

    patched = _run_local(data_dir, registry, "patch")
    assert patched.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert sorted(
        (item.variant_id, item.status)
        for item in _supplier_items(data_dir)
        if item.step_id == "patch"
    ) == [(name, "done") for name in sorted(_VARIANTS)]
    assert sorted(item.variant_id for item in _supplier_items(data_dir, "queued")) == sorted(
        _VARIANTS
    )
    assert {item.step_id for item in _supplier_items(data_dir, "queued")} == {"comfy"}

    generated = _run_generate(data_dir, registry, provider, journal)
    assert generated.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    done = _supplier_items(data_dir, "done")
    assert {(item.step_id, item.variant_id) for item in done if item.step_id != "patch"} == {
        (step, name) for name in _VARIANTS for step in ("comfy", "download", "server")
    }
    assert [item.step_id for item in _supplier_items(data_dir, "queued")] == ["stash"] * 4
    assert _supplier_items(data_dir, "failed") == []
    assert provider.created == []
    assert provider.destroyed == ["c1"]
    assert provider.instances == {}
    assert _GEN._journal_by_contract(data_dir, "c1").status == _GEN.generator_servers.DESTROYED

    encode_submissions = _submitted(comfy, "MiniMaxH3ImageToVideo")
    sample_submissions = _submitted(comfy, "SaveVideo")
    assert len(encode_submissions) == 4
    assert len(sample_submissions) == 4
    assert len(comfy.submitted) == 8
    assert len(comfy.downloads) == 4
    assert {graph["2"]["inputs"]["prompt"] for graph in encode_submissions} == set(
        _PROMPTS.values()
    )
    for graph in encode_submissions:
        assert graph["2"]["inputs"]["width"] == 544
        assert graph["2"]["inputs"]["height"] == 960
        assert 108 <= graph["2"]["inputs"]["length"] <= 132
        assert graph["4"]["class_type"] == "SaveConditioning"
        assert graph["5"]["class_type"] == "SaveLatent"
    for graph in sample_submissions:
        assert graph["12"]["inputs"] == {
            "image": ["11", 0],
            "width": 540,
            "height": 960,
            "x": 2,
            "y": 0,
        }
        assert graph["13"]["inputs"]["upscale_method"] == "lanczos"
        assert graph["13"]["inputs"]["width"] == 1080
        assert graph["13"]["inputs"]["height"] == 1920
        assert graph["14"]["inputs"]["fps"] == 24.0
        assert graph["15"]["class_type"] == "SaveVideo"

    work_dir = data_dir / "work" / "suppliers" / _SUPPLIER_ID
    for name in _VARIANTS:
        media = work_dir / f"h3_video_{name}.mp4"
        assert media.read_bytes() == _PAYLOADS[name]
    download_done = {item.variant_id: item for item in done if item.step_id == "download"}
    for name in _VARIANTS:
        outputs = download_done[name].outputs
        assert outputs["files"]["video"] == str((work_dir / f"h3_video_{name}.mp4").resolve())

    assert supplier.variants["shy"].steps[0].config["profile"]["gpu"] == "RTX 5090"

    stashed = _run_local(data_dir, registry, "stash")
    assert stashed.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert sorted(item.step_id for item in _supplier_items(data_dir, "done")) == sorted(
        ["comfy", "download", "patch", "server", "stash"] * 4
    )
    assert _supplier_items(data_dir, "queued") == []
    assert _supplier_items(data_dir, "failed") == []

    connection = _connection(data_dir)
    try:
        raw_items = raw_pool_db.list_raw_items(connection, supplier_id=_SUPPLIER_ID)
        assert raw_pool_db.count_raw_items(connection, supplier_id=_SUPPLIER_ID) == 4
    finally:
        connection.close()
    by_variant = {raw.variant_id: raw for raw in raw_items}
    assert set(by_variant) == set(_VARIANTS)
    for name in _VARIANTS:
        raw = by_variant[name]
        raw_id = hashlib.sha256(f"{_SUPPLIER_ID}:{name}:item-1".encode()).hexdigest()
        relative = f"raw/{_SUPPLIER_ID}/{name}/{raw_id}.mp4"
        assert raw.raw_id == raw_id
        assert raw.content_type == "video"
        assert raw.path == relative
        assert raw.meta == {"prompt_key": name}
        assert (data_dir / relative).read_bytes() == _PAYLOADS[name]
    assert not (data_dir / "content").exists()


def test_h3_video_refill_serves_all_four_variants(data_dir: Path) -> None:
    supplier = _setup_supplier(data_dir)
    connection = _connection(data_dir)
    try:
        created = run_supplier_refill(connection, data_dir, suppliers=[supplier], now=_NOW)
    finally:
        connection.close()
    assert created == 4
    queued = _supplier_items(data_dir, "queued")
    assert sorted(item.variant_id for item in queued) == sorted(_VARIANTS)
    assert {item.step_id for item in queued} == {"server"}
    assert {item.item_key for item in queued} == {"refill-000001"}

    connection = _connection(data_dir)
    try:
        repeated = run_supplier_refill(connection, data_dir, suppliers=[supplier], now=_NOW)
    finally:
        connection.close()
    assert repeated == 0
    assert len(_supplier_items(data_dir, "queued")) == 4


def test_h3_video_empty_raw_pool_claim_retries_without_failing(data_dir: Path) -> None:
    _setup_supplier(data_dir)
    connection = _connection(data_dir)
    state = ItemStatePort()
    state.bind(connection, [], owner=_SUPPLIER_OWNER, now=_NOW)
    try:
        context = CubeContext(
            data_dir=data_dir,
            work_dir=data_dir / "work",
            state=state,
            owner_id="dating/profile_1",
            variant_id="video",
            step_id="claim",
            content_type="video",
        )
        result = ClaimCube().run(
            [CubeItem(key="item-1")],
            {"supplier": _SUPPLIER_ID, "variant": "shy"},
            context=context,
        )
    finally:
        connection.close()
    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert outcome.reason == f"no raw items for supplier {_SUPPLIER_ID}"


def test_h3_video_comfy_4xx_fails_item_and_destroys_server(
    data_dir: Path,
) -> None:
    _setup_supplier(data_dir)
    link = _server_link()
    _seed_done_step(data_dir, "shy", "server", {"server": dict(link)}, state={"server": dict(link)})
    _seed_done_step(data_dir, "shy", "patch", {"document": _patched_document("shy")})
    _enqueue_step(data_dir, "shy", "comfy")
    provider = _GEN._Provider(instances={"c1": _live_instance()})
    _GEN._seed_journal(data_dir, status="ready")
    comfy = _GEN._FakeComfy(submit_errors=[_GEN.ComfyError("ComfyUI: ошибка HTTP 400")])
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    registry = _registry(data_dir, provider, journal, comfy)

    report = _run_generate(data_dir, registry, provider, journal, step="comfy")

    assert report.code() in {"failed", "partial"}
    failed = _supplier_items(data_dir, "failed")
    assert len(failed) == 1
    assert failed[0].step_id == "comfy"
    assert failed[0].reason and "400" in failed[0].reason
    assert comfy.submitted == []
    assert provider.destroyed == ["c1"]
    assert provider.instances == {}
    assert _supplier_items(data_dir, "queued") == []


def test_h3_video_comfy_empty_result_retries_without_failing(
    data_dir: Path,
) -> None:
    _setup_supplier(data_dir)
    link = _server_link()
    _seed_done_step(data_dir, "shy", "server", {"server": dict(link)}, state={"server": dict(link)})
    _seed_done_step(data_dir, "shy", "patch", {"document": _patched_document("shy")})
    _enqueue_step(data_dir, "shy", "comfy")
    provider = _GEN._Provider(instances={"c1": _live_instance()})
    _GEN._seed_journal(data_dir, status="ready")
    comfy = _GEN._FakeComfy(
        histories={prompt: {"outputs": {}} for prompt in ("p1", "p2", "p3")},
        auto_history=False,
    )
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    registry = _registry(data_dir, provider, journal, comfy)

    report = _run_generate(data_dir, registry, provider, journal, step="comfy")

    assert report.code() == "retry"
    queued = _supplier_items(data_dir, "queued")
    assert len(queued) == 1
    assert queued[0].step_id == "comfy"
    assert queued[0].reason
    assert _supplier_items(data_dir, "failed") == []
    assert provider.destroyed == ["c1"]
    assert provider.instances == {}


def test_h3_video_comfy_timeout_returns_retry(data_dir: Path) -> None:
    sample = json.loads(_SAMPLE_GRAPH.read_text(encoding="utf-8"))
    comfy = _GEN._FakeComfy(auto_history=False)
    cube = ComfyCube(_GEN._settings(data_dir), transport=comfy, sleep=lambda _seconds: None)
    config = {
        "stages": [{"graph": sample, "outputs": {"video": "15"}}],
        "attempts": 2,
        "timeout": 0.01,
        "poll_interval": 0.001,
    }
    context = CubeContext(data_dir=data_dir, work_dir=data_dir)
    result = cube.run(
        [CubeItem(key="item-1", inputs={"server": _server_link()})],
        config,
        context=context,
    )
    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert outcome.reason and "стадия 1" in outcome.reason
    assert len(comfy.submitted) == 1


def test_h3_video_server_rents_5090_and_gives_up_when_system_stats_silent(
    data_dir: Path,
) -> None:
    supplier = _setup_supplier(data_dir)
    server_config = supplier.variants["shy"].steps[0].config
    provider = _RecordingProvider()
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    settings = GeneratorSettings(
        output_dir=data_dir / "generated",
        vast_api_token="token",
        server_ready_timeout=60,
        comfy_health_timeout=10,
        rent_pool_size=1,
    )
    cube = ServerCube(
        settings,
        provider=provider,
        journal=journal,
        transport=_GEN._FakeComfy(),
        healthy=lambda _connection: False,
        sleep=lambda _seconds: None,
        clock=_JumpClock(),
    )
    context = CubeContext(data_dir=data_dir, work_dir=data_dir / "work")
    result = cube.run([CubeItem(key="item-1")], server_config, context=context)

    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert outcome.reason and "ComfyUI не ожил" in outcome.reason
    assert provider.queries
    query = provider.queries[0]
    assert query["gpu_name"] == {"in": ["RTX 5090"]}
    assert query["dph_total"] == {"lte": 1.5}
    assert provider.created
    assert provider.created[0]["label"] == "content-factory-generator"
    assert provider.destroyed == ["c1"]
    assert provider.instances == {}


def _rewrite_graph_marker(data_dir: Path, marker: object) -> None:
    path = data_dir / "suppliers" / _SUPPLIER_ID / "supplier.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    stages = data["recipe"]["variants"]["shy"]["steps"][2]["config"]["stages"]
    stages[1]["graph"] = {"$file": marker}
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


@pytest.mark.parametrize(
    "marker",
    ["/etc/passwd", "../h3_video_encode_graph.json", "nested/../../supplier.yaml"],
)
def test_h3_video_file_marker_rejects_escape(data_dir: Path, marker: str) -> None:
    _setup_supplier(data_dir)
    _rewrite_graph_marker(data_dir, marker)
    with pytest.raises(SupplierError, match=r"\$file"):
        get_supplier(data_dir, _SUPPLIER_ID)


def test_h3_video_file_marker_rejects_symlink(data_dir: Path) -> None:
    _setup_supplier(data_dir)
    outside = data_dir / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    link = data_dir / "suppliers" / _SUPPLIER_ID / "outside.json"
    link.symlink_to(outside)
    _rewrite_graph_marker(data_dir, "outside.json")
    with pytest.raises(SupplierError, match=r"\$file"):
        get_supplier(data_dir, _SUPPLIER_ID)


def test_h3_video_supplier_rejects_legacy_production(data_dir: Path) -> None:
    _setup_supplier(data_dir)
    path = data_dir / "suppliers" / _SUPPLIER_ID / "supplier.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["production"] = {"step": "comfy", "type": "video"}
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    with pytest.raises(SupplierError, match="production запрещён"):
        get_supplier(data_dir, _SUPPLIER_ID)


def test_h3_video_fixture_does_not_touch_app_data() -> None:
    app_data = _REPO_ROOT / "app_data"
    before = _app_data_snapshot(app_data)
    assert _app_data_snapshot(app_data) == before
