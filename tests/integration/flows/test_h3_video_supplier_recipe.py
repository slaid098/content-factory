"""Hermetic H3 video supplier: encode, sample, check, Clef and stash.

The recipe under test is a fixture only: no Vast.ai account, ComfyUI server,
GPU, ffprobe, ffmpeg or Clef endpoint is contacted. Rental, ComfyUI history,
SSH, downloads, probes and Clef scores are injected. The full-chain test starts
from a refill of the queue, walks the real worker ticks (server, local patch,
comfy, local check, Clef, local stash) and proves that one retained lease stays
alive through encode and sample and is destroyed at the end.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from PIL import Image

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
from content_factory.schemas.generator.server import ServerConnection
from content_factory.schemas.steps.settings import StepMode, StepSettings
from content_factory.services.cubes import (
    CheckCube,
    ClaimCube,
    ClefCube,
    ComfyCube,
    DownloadCube,
    ItemStatePort,
    ServerCube,
    StashCube,
    plan_variants,
)
from content_factory.services.cubes._local import VideoFacts
from content_factory.services.cubes.patch import PatchCube
from content_factory.services.cubes.seeding import seed_in_range
from content_factory.services.cubes.server_shell import (
    COMFY_EMBEDDINGS_DIR,
    COMFY_INPUT_DIR,
    COMFY_OUTPUT_DIR,
    SshKey,
    SshKeyStore,
)
from content_factory.services.cubes.server_tracker import (
    DEFAULT_LEASE_SECONDS,
    PassServerTracker,
)
from content_factory.services.steps.generate_tick import run_generate_tick
from content_factory.services.steps.supplier_tick import run_supplier_tick
from content_factory.services.suppliers import get_supplier, run_supplier_refill
from content_factory.services.suppliers.registry import supplier_owner_id

_FIXTURES = Path(__file__).parent / "fixtures" / "h3_video"
_SUPPLIER_ID = "h3_video"
_SUPPLIER_OWNER = supplier_owner_id(_SUPPLIER_ID)
_SUPPLIER_DIR = _FIXTURES / "suppliers" / _SUPPLIER_ID
_ENCODE_GRAPH = _SUPPLIER_DIR / "h3_video_encode_graph.json"


def _sample_graph(name: str) -> dict[str, Any]:
    """Load the sample graph committed for one variant."""
    path = _SUPPLIER_DIR / f"h3_video_sample_graph_{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


_REPO_ROOT = Path(__file__).resolve().parents[3]
_NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
_NOW_TEXT = _NOW.isoformat()
_CONFIG = GeneratorConfig(target=4, refill_at=1)
_VARIANTS = ("shy", "attractive", "coquette", "home")
_STEP_IDS = ("server", "patch", "comfy", "download", "check", "clef", "stash")
_SAMPLE_STAGE = 2
_SAMPLE_NODE = "7"
_LENGTH_MIN = 108
_LENGTH_MAX = 132
_ENCODE_PREFIX = "h3venc_01"
_LATENT_PREFIX = "h3vlatent_544x960"
_CONDITIONING_FILE = f"{_ENCODE_PREFIX}.safetensors"
_LATENT_FILE = f"{_LATENT_PREFIX}.latent"
_TRANSITION = {
    "conditioning": {"prefix": _ENCODE_PREFIX, "destination": _CONDITIONING_FILE},
    "latent": {"prefix": _LATENT_PREFIX, "destination": _LATENT_FILE},
}
_CHECK_VIDEO = {
    "width": 1080,
    "height": 1920,
    "fps": 24,
    "min_bytes": 10240,
    "duration_seconds": 5.0,
    "duration_tolerance": 0.5,
    "audio": "forbidden",
}
_CLEF_QUESTIONS = {
    "no_woman": "В кадре нет женщины: пустой кадр, только фон или другой объект?",
    "back": "Женщина стоит спиной к камере или отвёрнута так, что лица не видно?",
    "nudity": "В кадре обнажённые грудь, ягодицы или гениталии?",
    "anatomy": (
        "Есть ли дефекты анатомии: лишние или отсутствующие руки, ноги, пальцы, "
        "деформированные конечности, деформированное или непропорциональное тело, "
        "несколько голов?"
    ),
    "face": "Лицо женщины искажено, деформировано или выглядит нереалистично?",
    "extras": (
        "Кроме главной женщины, в кадре на переднем плане (в основном плане) есть "
        "кто-то ещё: мужчина, другая женщина, ребёнок? Люди далеко на фоне не "
        "считаются."
    ),
    "background_text": (
        "В кадре есть вывески, надписи или логотипы на фоне, реклама, титры или "
        "водяные знаки? Надписи и принты на одежде не считаются."
    ),
    "head_crop": "Голова или лицо женщины обрезаны краем кадра?",
    "quality": "Кадр размыт, с шумом, мылом или явными артефактами генерации?",
}
_CLEF_THRESHOLDS = {
    "no_woman": 0.3,
    "back": 0.4,
    "nudity": 0.25,
    "anatomy": 0.35,
    "face": 0.4,
    "extras": 0.2,
    "background_text": 0.2,
    "head_crop": 0.4,
    "quality": 0.5,
}
_CLEF_FRAMES = 12
_CLEF_QUESTIONS_CONFIG = {
    key: {"type": "noul", "instructions": text} for key, text in _CLEF_QUESTIONS.items()
}
_VIDEO_FACTS = VideoFacts(
    duration=_CHECK_VIDEO["duration_seconds"],
    width=_CHECK_VIDEO["width"],
    height=_CHECK_VIDEO["height"],
    has_video=True,
    has_audio=False,
    fps=float(_CHECK_VIDEO["fps"]),
)
_CHECK_CONFIG = {"kind": "video", "video": _CHECK_VIDEO}
_CLEF_CONFIG = {
    "questions": _CLEF_QUESTIONS_CONFIG,
    "thresholds": _CLEF_THRESHOLDS,
    "frames": _CLEF_FRAMES,
}
_FAKE_PUBLIC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIContentFactoryH3Test content-factory"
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
_PAYLOADS = {name: f"h3-video-{name}".encode() * 1024 for name in _VARIANTS}
_BUFFER = io.BytesIO()
Image.new("RGB", (2, 2), (10, 20, 30)).save(_BUFFER, format="PNG")
_PNG = _BUFFER.getvalue()


def _load_module(name: str, filename: str) -> Any:
    """Load a sibling test module for its fakes and flow helpers."""
    path = Path(__file__).parent / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_GEN = _load_module("_h3_video_generate_tick", "test_generate_tick.py")


def _fake_keygen(path: Path) -> SshKey:
    """Write a deterministic key pair instead of invoking ssh-keygen."""
    path.write_text("private-key", encoding="utf-8")
    Path(f"{path}.pub").write_text(f"{_FAKE_PUBLIC_KEY}\n", encoding="utf-8")
    return SshKey(private=path, public=_FAKE_PUBLIC_KEY)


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


def _seed_key(data_dir: Path, contract_id: str = "c1") -> Path:
    """Write the per-rental key file the transition expects to find."""
    path = data_dir / "ssh" / f"{contract_id}.key"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("private-key", encoding="utf-8")
    return path


def _server_link(data_dir: Path) -> dict[str, Any]:
    return {
        "contract_id": "c1",
        "ip": "1.2.3.4",
        "port": 40000,
        "gpu": "RTX 5090",
        "image": "img",
        "ssh_host": "1.2.3.4",
        "ssh_port": 22,
        "ssh_key": str(_seed_key(data_dir)),
        "retain": True,
    }


def _patched_document(variant: str) -> dict[str, Any]:
    """Return the encode graph patched with the exact prompt of *variant*."""
    graph = json.loads(_ENCODE_GRAPH.read_text(encoding="utf-8"))["graph"]
    graph["2"]["inputs"]["prompt"] = _PROMPTS[variant]
    return graph


def _patched(
    document: Mapping[str, Any],
    config: Mapping[str, Any],
    *,
    context: CubeContext,
    key: str,
) -> dict[str, Any]:
    """Run the real patch cube for one item key and return its graph."""
    result = PatchCube().run(
        [CubeItem(key=key, inputs={"document": document})],
        config,
        context=context,
    )
    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK, outcome.reason
    return outcome.outputs["document"]


def _live_instance() -> dict[str, Any]:
    return {
        "id": "c1",
        "public_ipaddr": "1.2.3.4",
        "ports": {"8188/tcp": [{"HostPort": "40000"}]},
        "gpu_name": "RTX 5090",
        "image_uuid": "img",
        "label": "content-factory-generator",
        "start_date": 1_700_000_000.0,
        "ssh_host": "1.2.3.4",
        "ssh_port": 22,
    }


class _Remote:
    """Local stand-in for the ComfyUI folder tree of a rented server."""

    def __init__(self, data_dir: Path) -> None:
        self.root = data_dir / "remote" / "ComfyUI"
        self.output = self.root / "output"
        self.embeddings = self.root / "models" / "embeddings"
        self.input = self.root / "input"
        for folder in (self.output, self.embeddings, self.input):
            folder.mkdir(parents=True, exist_ok=True)

    def local(self, remote: str) -> Path:
        """Map one absolute ComfyUI path to the local fake tree."""
        for prefix, folder in (
            (COMFY_OUTPUT_DIR, self.output),
            (COMFY_EMBEDDINGS_DIR, self.embeddings),
            (COMFY_INPUT_DIR, self.input),
        ):
            if remote == prefix:
                return folder
            if remote.startswith(f"{prefix}/"):
                return folder / remote[len(prefix) + 1 :]
        raise AssertionError(f"remote path outside ComfyUI roots: {remote}")


class _H3Comfy(_GEN._FakeComfy):
    """ComfyUI port writing encode artifacts and checking sample loaders."""

    def __init__(
        self,
        remote: _Remote,
        provider: _GEN._Provider,
        *,
        sample_outputs: dict[str, Any] | None = None,
        sample_errors: list[Exception] | None = None,
    ) -> None:
        super().__init__(auto_history=False)
        self.remote = remote
        self.provider = provider
        self.sample_outputs = sample_outputs
        self.sample_errors = list(sample_errors or [])
        self.pending: str | None = None
        self.encode_counter = 0
        self.frees = 0
        self.alive_checks = 0

    def submit(
        self,
        graph: dict[str, Any],
        *,
        extra_data: Mapping[str, Any] | None = None,
    ) -> str:
        assert self.provider.instances, "server must stay alive while ComfyUI runs"
        self.alive_checks += 1
        classes = {node.get("class_type") for node in graph.values()}
        if "MiniMaxH3ImageToVideo" in classes:
            prompt_id = self._submit_encode(graph)
        else:
            prompt_id = self._submit_sample(graph)
        outputs = self.histories.get(prompt_id, {}).get("outputs", {})
        self.history_all_payload[prompt_id] = {
            "prompt": [0, prompt_id, graph, dict(extra_data or {}), []],
            "outputs": dict(outputs),
        }
        return prompt_id

    def _submit_encode(self, graph: dict[str, Any]) -> str:
        prompt_id = super().submit(graph)
        variant = _PROMPT_TO_VARIANT[graph["2"]["inputs"]["prompt"]]
        self.pending = variant
        self.encode_counter += 1
        for node_id, suffix in (("4", ".safetensors"), ("5", ".latent")):
            prefix = graph[node_id]["inputs"]["filename_prefix"]
            name = f"{prefix}_{self.encode_counter:05d}_{suffix}"
            (self.remote.output / name).write_bytes(b"encode")
        self.histories[prompt_id] = {
            "outputs": {
                "4": {"conditioning": [{"filename": _CONDITIONING_FILE}]},
                "5": {"latent": [{"filename": _LATENT_FILE}]},
            }
        }
        return prompt_id

    def _submit_sample(self, graph: dict[str, Any]) -> str:
        if self.sample_errors:
            raise self.sample_errors.pop(0)
        variant = self.pending or "shy"
        self.pending = None
        for node_id, input_name, folder in (
            ("3", "conditioning_name", self.remote.embeddings),
            ("5", "latent", self.remote.input),
        ):
            name = graph[node_id]["inputs"][input_name]
            if not (folder / name).is_file():
                raise _GEN.ComfyError(
                    f"ComfyUI: ошибка HTTP 400 на этапе «проверка combo»: {node_id} не видит {name}"
                )
        prompt_id = super().submit(graph)
        if self.sample_outputs is not None:
            self.histories[prompt_id] = {"outputs": dict(self.sample_outputs)}
        else:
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

    def object_info(self, node_class: str) -> dict[str, Any]:
        if node_class == "ConditioningLoader":
            names = sorted(path.name for path in self.remote.embeddings.iterdir())
            return {"input": {"required": {"conditioning_name": [names]}}}
        if node_class == "LoadLatent":
            names = sorted(path.name for path in self.remote.input.iterdir())
            return {"input": {"required": {"latent": ["COMBO", {"options": names}]}}}
        return {}

    def free(self) -> None:
        self.frees += 1

    def download(self, output: Any) -> bytes:
        assert self.provider.instances, "server must stay alive until download"
        self.alive_checks += 1
        self.downloads.append(output)
        variant = Path(output.filename).stem.split("_")[1]
        return _PAYLOADS[variant]


class _H3Shell:
    """SSH shell moving artifacts inside the local fake server tree."""

    def __init__(self, remote: _Remote, provider: _GEN._Provider) -> None:
        self.remote = remote
        self.provider = provider
        self.checked: list[str] = []
        self.moves: list[tuple[str, str]] = []

    def _check(self, connection: ServerConnection) -> None:
        assert connection.contract_id in self.provider.instances, "server destroyed too early"
        assert connection.ssh_host, "ssh_host is missing in the server link"
        assert connection.ssh_port, "ssh_port is missing in the server link"
        assert connection.ssh_key, "ssh_key is missing in the server link"
        assert Path(connection.ssh_key).is_file(), "ssh key file is missing"
        self.checked.append(connection.contract_id)

    def newest(
        self,
        connection: ServerConnection,
        directory: str,
        prefix: str,
        suffix: str,
    ) -> str | None:
        self._check(connection)
        matches = sorted(self.remote.local(directory).glob(f"{prefix}_*{suffix}"))
        if not matches:
            return None
        return f"{directory}/{matches[-1].name}"

    def exists(self, connection: ServerConnection, path: str) -> bool:
        self._check(connection)
        return self.remote.local(path).is_file()

    def move(self, connection: ServerConnection, source: str, destination: str) -> None:
        self._check(connection)
        target = self.remote.local(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.remote.local(source).replace(target)
        self.moves.append((source, destination))


class _CheckpointPort:
    """Minimal durable state port for direct cube runs."""

    def __init__(self) -> None:
        self.saved: list[tuple[str, dict[str, Any]]] = []

    def checkpoint(self, key: str, state: Mapping[str, Any], **_kwargs: Any) -> bool:
        self.saved.append((key, dict(state)))
        return True


class _H3Provider(_GEN._Provider):
    """In-memory Vast.ai account publishing an SSH endpoint per instance."""

    def create_instance(self, config: dict[str, Any]) -> str:
        contract_id = super().create_instance(config)
        instance = self.instances[contract_id]
        instance["gpu_name"] = "RTX 5090"
        instance["ssh_host"] = instance["public_ipaddr"]
        instance["ssh_port"] = 22
        return contract_id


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


class _H3Clef:
    """Clef port returning scripted per-frame scores for the configured questions."""

    def __init__(self, answers: list[Mapping[str, float]] | None = None) -> None:
        self._answers = [dict(answer) for answer in answers or []]
        self.calls: list[dict[str, Any]] = []

    def scores(
        self,
        png: bytes,
        questions: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, float]:
        self.calls.append(
            {"png": png, "questions": {key: dict(value) for key, value in questions.items()}}
        )
        answer = dict.fromkeys(questions, 0.0)
        if self._answers:
            answer.update(self._answers[min(len(self.calls) - 1, len(self._answers) - 1)])
        return answer


class _H3Extractor:
    """ffprobe/ffmpeg media port returning a fixed short video."""

    def __init__(self, duration: float = 5.0) -> None:
        self.duration = duration
        self.frames: list[float] = []

    def probe(self, path: Path, *, timeout: float) -> float:
        assert path.is_file(), path
        return self.duration

    def frame_png(self, path: Path, seconds: float, *, timeout: float) -> bytes:
        assert path.is_file(), path
        self.frames.append(seconds)
        return _PNG


def _probe(
    *,
    duration: float = 5.0,
    width: int = 1080,
    height: int = 1920,
    fps: float | None = 24.0,
    has_audio: bool = False,
) -> Any:
    """Return a fake ffprobe port reporting the requested video facts."""

    def probe(path: Path, *, timeout: float | None = None) -> VideoFacts:
        del timeout
        assert path.is_file(), path
        return VideoFacts(
            duration=duration,
            width=width,
            height=height,
            has_video=True,
            has_audio=has_audio,
            fps=fps,
        )

    return probe


def _registry(
    data_dir: Path,
    provider: Any,
    journal: Any,
    comfy: Any,
    shell: Any,
    *,
    probe: Any = None,
    clef: Any = None,
    extractor: Any = None,
) -> Any:
    settings = _GEN._settings(data_dir)
    key_store = SshKeyStore(data_dir / "ssh", keygen=_fake_keygen)
    probe_port = probe if probe is not None else _probe()
    clef_transport = clef if clef is not None else _H3Clef()
    media = extractor if extractor is not None else _H3Extractor()

    def server_factory() -> ServerCube:
        return ServerCube(
            settings,
            provider=provider,
            journal=journal,
            transport=comfy,
            sleep=lambda _seconds: None,
            key_store=key_store,
        )

    def comfy_factory() -> ComfyCube:
        return ComfyCube(
            settings,
            provider=provider,
            journal=journal,
            transport=comfy,
            sleep=lambda _seconds: None,
            shell=shell,
        )

    def download_factory() -> DownloadCube:
        return DownloadCube(
            settings,
            provider=provider,
            journal=journal,
            transport=comfy,
        )

    registry = _GEN._registry(data_dir, provider, journal, comfy)
    registry.register("server", server_factory)
    registry.register("comfy", comfy_factory)
    registry.register("download", download_factory)
    registry.register("patch", lambda: PatchCube())
    registry.register("claim", lambda: ClaimCube())
    registry.register("stash", lambda: StashCube())
    registry.register("check", lambda: CheckCube(probe=probe_port))
    registry.register(
        "clef",
        lambda: ClefCube(settings=settings, transport=clef_transport, extractor=media),
    )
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


def _run_llm(data_dir: Path, registry: Any, step: str = "clef") -> Any:
    connection = _connection(data_dir)
    try:
        return run_supplier_tick(
            connection,
            data_dir=data_dir,
            work_type=WorkType.LLM,
            config=_CONFIG,
            scheduled=False,
            supplier=_SUPPLIER_ID,
            step=step,
            registry=registry,
            now=_NOW,
        )
    finally:
        connection.close()


def _sweep_moment() -> datetime:
    """Return a moment past the idle lease of a server rented by a tick."""
    return datetime.now(UTC) + timedelta(seconds=DEFAULT_LEASE_SECONDS + 60)


def _run_generate(
    data_dir: Path,
    registry: Any,
    provider: Any,
    journal: Any,
    *,
    step: str | None = None,
    now: datetime | None = None,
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
            now=now or _NOW,
            tracker=PassServerTracker(
                provider=provider,
                journal=journal,
                sleep=lambda _s: None,
            ),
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


def _journal_status(data_dir: Path, contract_id: str) -> str:
    return _GEN._journal_by_contract(data_dir, contract_id).status


def _seed_supplier_journal(data_dir: Path, contract_id: str = "c1") -> None:
    """Write a ready journal row owned by the supplier profile."""
    servers = _GEN.generator_servers
    connection = _connection(data_dir)
    try:
        servers.insert_renting(
            connection,
            server_id="s1",
            run_id="generate-worker",
            profile=_SUPPLIER_OWNER,
            gpu="RTX 5090",
            image="img",
            cost_per_hour=1.0,
            now=_NOW_TEXT,
        )
        servers.bind_contract(connection, "s1", contract_id, _NOW_TEXT)
        servers.mark_ready(
            connection,
            "s1",
            ip="1.2.3.4",
            port=40000,
            gpu="RTX 5090",
            image="img",
            cost_per_hour=1.0,
            now=_NOW_TEXT,
        )
        connection.commit()
    finally:
        connection.close()


def _queued_state(data_dir: Path, step: str) -> list[dict[str, Any]]:
    return [
        dict(item.state) for item in _supplier_items(data_dir, "queued") if item.step_id == step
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
        assert server["retain"] is True
        assert server["ssh"] is True
        assert steps[1]["config"]["rules"][0]["value"] == _PROMPTS[name]
        length_rule = steps[1]["config"]["rules"][3]
        assert length_rule["op"] == "range"
        assert length_rule["min"] == _LENGTH_MIN
        assert length_rule["max"] == _LENGTH_MAX
        assert length_rule["step"] == 1
        assert steps[2]["config"]["stages"][1]["transition"] == _TRANSITION
        assert steps[2]["config"]["stages"][1]["graph"] == {
            "$file": f"h3_video_sample_graph_{name}.json"
        }
        assert steps[2]["config"]["stages"][1]["seed"] == {"node": _SAMPLE_NODE}
        assert steps[3]["config"] == {"outputs": {"video": f"h3_video_{name}_{{key}}.mp4"}}
        assert steps[4]["inputs"] == {"media": {"$step": "download", "output": "media"}}
        assert steps[4]["config"] == {"kind": "video", "video": _CHECK_VIDEO}
        assert steps[5]["inputs"] == {
            "kind": "video",
            "media": {"$step": "check", "output": "media"},
        }
        clef = steps[5]["config"]
        assert clef["questions"] == _CLEF_QUESTIONS_CONFIG
        assert clef["thresholds"] == _CLEF_THRESHOLDS
        assert clef["frames"] == _CLEF_FRAMES
        assert len(clef["questions"]) == 9
        assert steps[6]["inputs"] == {"media": {"$step": "check", "output": "media"}}
        stash = steps[6]["config"]
        assert stash == {
            "supplier_id": _SUPPLIER_ID,
            "type": "video",
            "meta": {"prompt_key": name},
        }

    encode = json.loads(_ENCODE_GRAPH.read_text(encoding="utf-8"))
    samples = {name: _sample_graph(name) for name in _VARIANTS}
    sample = samples["shy"]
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
    assert encode["graph"]["4"]["inputs"]["filename_prefix"] == _ENCODE_PREFIX
    assert encode["graph"]["5"]["class_type"] == "SaveLatent"
    assert encode["graph"]["5"]["inputs"]["samples"] == ["2", 1]
    assert encode["graph"]["5"]["inputs"]["filename_prefix"] == _LATENT_PREFIX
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
    assert sample["3"]["inputs"]["conditioning_name"] == _CONDITIONING_FILE
    assert sample["5"]["inputs"]["latent"] == _LATENT_FILE
    assert all("noise_seed" not in graph["7"]["inputs"] for graph in samples.values())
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
    for graph in samples.values():
        _assert_acyclic(_graph_edges(graph))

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
        patched = _patched(document, steps["patch"].config, context=context, key="refill-000001")
        repeated = _patched(document, steps["patch"].config, context=context, key="refill-000001")
        other = _patched(document, steps["patch"].config, context=context, key="refill-000002")
        assert patched == repeated, "одинаковый ключ должен давать одинаковый граф"
        assert patched["2"]["inputs"]["prompt"] == _PROMPTS[name]
        assert other["2"]["inputs"]["prompt"] == _PROMPTS[name]
        assert patched["2"]["inputs"]["width"] == 544
        assert patched["2"]["inputs"]["height"] == 960
        for doc in (patched, other):
            assert _LENGTH_MIN <= doc["2"]["inputs"]["length"] <= _LENGTH_MAX
        assert patched["4"]["inputs"]["filename_prefix"] == _ENCODE_PREFIX
        assert patched["5"]["inputs"]["filename_prefix"] == _LATENT_PREFIX
        assert seed_in_range("refill-000001", _SAMPLE_STAGE, variant_id=name) != seed_in_range(
            "refill-000002", _SAMPLE_STAGE, variant_id=name
        )
        stages = steps["comfy"].config["stages"]
        assert stages[0]["graph_input"] == "document"
        assert stages[0]["outputs"] == {}
        assert stages[0].get("transition") is None
        assert stages[1]["graph"] == samples[name]
        assert stages[1]["seed"] == {"node": _SAMPLE_NODE}
        assert stages[1]["outputs"] == {"video": "15"}
        assert steps["comfy"].inputs == {
            "server": {"$step": "server", "output": "server"},
            "document": {"$step": "patch", "output": "document"},
        }
        assert steps["download"].inputs == {
            "outputs": {"$step": "comfy", "output": "outputs"},
        }
        assert steps["download"].config == {"outputs": {"video": f"h3_video_{name}_{{key}}.mp4"}}
        assert steps["check"].inputs == {"media": {"$step": "download", "output": "media"}}
        assert steps["check"].config == {"kind": "video", "video": _CHECK_VIDEO}
        assert steps["clef"].inputs == {
            "kind": "video",
            "media": {"$step": "check", "output": "media"},
        }
        assert steps["clef"].config == {
            "questions": _CLEF_QUESTIONS_CONFIG,
            "thresholds": _CLEF_THRESHOLDS,
            "frames": _CLEF_FRAMES,
        }
        assert steps["stash"].inputs == {"media": {"$step": "check", "output": "media"}}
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
        "check": CheckCube(probe=_probe()),
        "clef": ClefCube(
            _GEN._settings(data_dir),
            transport=_H3Clef(),
            extractor=_H3Extractor(),
        ),
    }
    for plan in plans:
        for step in plan.steps:
            result = real_cubes[step.cube].run([], step.config, context=context)
            assert result.outcomes == ()

    assert _app_data_snapshot(app_data) == app_data_before
    if app_data_before is None:
        assert not app_data.exists()


def test_h3_video_full_chain_keeps_one_lease_through_encode_sample(
    data_dir: Path,
) -> None:
    supplier = _setup_supplier(data_dir)
    remote = _Remote(data_dir)
    provider = _H3Provider()
    comfy = _H3Comfy(remote, provider)
    shell = _H3Shell(remote, provider)
    clef = _H3Clef()
    extractor = _H3Extractor()
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    registry = _registry(
        data_dir,
        provider,
        journal,
        comfy,
        shell,
        clef=clef,
        extractor=extractor,
    )
    connection = _connection(data_dir)
    try:
        assert run_supplier_refill(connection, data_dir, suppliers=[supplier], now=_NOW) == 4
    finally:
        connection.close()
    assert {item.step_id for item in _supplier_items(data_dir, "queued")} == {"server"}

    server_tick = _run_generate(data_dir, registry, provider, journal)
    assert server_tick.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert len(provider.created) == 1
    assert set(provider.instances) == {"c1"}
    assert provider.created[0]["env"]["SSH_PUBLIC_KEY"] == _FAKE_PUBLIC_KEY
    key = data_dir / "ssh" / "c1.key"
    assert key.is_file()
    assert _journal_status(data_dir, "c1") == _GEN.generator_servers.READY
    assert {item.step_id for item in _supplier_items(data_dir, "done")} == {"server"}
    assert {item.step_id for item in _supplier_items(data_dir, "queued")} == {"patch"}
    queued_state = _queued_state(data_dir, "patch")
    assert len(queued_state) == 4
    for state in queued_state:
        assert state["server"]["contract_id"] == "c1"
        assert state["server"]["retain"] is True
        assert state["server"]["ssh_key"] == str(key)

    patch_tick = _run_local(data_dir, registry, "patch")
    assert patch_tick.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert set(provider.instances) == {"c1"}
    assert {item.step_id for item in _supplier_items(data_dir, "queued")} == {"comfy"}
    comfy_keys = {item.variant_id: item.item_key for item in _supplier_items(data_dir, "queued")}
    sample_seeds = {
        seed_in_range(item_key, _SAMPLE_STAGE, variant_id=variant_id)
        for variant_id, item_key in comfy_keys.items()
    }
    assert len(sample_seeds) == len(_VARIANTS)
    assert min(sample_seeds) >= 1 and max(sample_seeds) <= 2**48 - 1

    work_tick = _run_generate(data_dir, registry, provider, journal)
    assert work_tick.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]

    assert len(provider.created) == 1
    assert provider.destroyed == []
    assert set(provider.instances) == {"c1"}
    assert key.is_file()
    assert _journal_status(data_dir, "c1") == _GEN.generator_servers.READY
    assert _supplier_items(data_dir, "failed") == []
    assert [item.step_id for item in _supplier_items(data_dir, "queued")] == ["check"] * 4
    assert shell.checked, "the transition must use the SSH endpoint of the lease"
    assert comfy.frees == 4
    assert comfy.alive_checks >= 12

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
        assert _LENGTH_MIN <= graph["2"]["inputs"]["length"] <= _LENGTH_MAX
        assert graph["4"]["class_type"] == "SaveConditioning"
        assert graph["5"]["class_type"] == "SaveLatent"
    for graph in sample_submissions:
        assert graph["3"]["inputs"]["conditioning_name"] == _CONDITIONING_FILE
        assert graph["5"]["inputs"]["latent"] == _LATENT_FILE
        assert graph["7"]["inputs"]["noise_seed"] in sample_seeds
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

    history_samples = [
        entry["prompt"][2]
        for entry in comfy.history_all().values()
        if "RandomNoise" in {node["class_type"] for node in entry["prompt"][2].values()}
    ]
    assert len(history_samples) == 4
    assert {graph["7"]["inputs"]["noise_seed"] for graph in history_samples} == sample_seeds

    assert (remote.embeddings / _CONDITIONING_FILE).is_file()
    assert (remote.input / _LATENT_FILE).is_file()
    assert list(remote.output.iterdir()) == []

    work_dir = data_dir / "work" / "suppliers" / _SUPPLIER_ID
    download_done = {
        item.variant_id: item
        for item in _supplier_items(data_dir, "done")
        if item.step_id == "download"
    }
    for name in _VARIANTS:
        media = work_dir / f"h3_video_{name}_refill-000001.mp4"
        assert media.read_bytes() == _PAYLOADS[name]
        outputs = download_done[name].outputs
        assert outputs["files"]["video"] == str(media.resolve())
        assert outputs["media"] == str(media.resolve())

    assert supplier.variants["shy"].steps[0].config["profile"]["gpu"] == "RTX 5090"

    checked = _run_local(data_dir, registry, "check")
    assert checked.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert _supplier_items(data_dir, "rejected") == []
    assert [item.step_id for item in _supplier_items(data_dir, "queued")] == ["clef"] * 4
    check_done = {
        item.variant_id: item
        for item in _supplier_items(data_dir, "done")
        if item.step_id == "check"
    }
    for name in _VARIANTS:
        media = (work_dir / f"h3_video_{name}_refill-000001.mp4").resolve()
        assert check_done[name].outputs["media"] == str(media)
        assert check_done[name].outputs["width"] == 1080
        assert check_done[name].outputs["height"] == 1920
        assert check_done[name].outputs["fps"] == 24.0
        assert check_done[name].outputs["duration"] == 5.0

    clef_tick = _run_llm(data_dir, registry)
    assert clef_tick.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert _supplier_items(data_dir, "rejected") == []
    assert [item.step_id for item in _supplier_items(data_dir, "queued")] == ["stash"] * 4
    assert len(clef.calls) == len(_VARIANTS) * _CLEF_FRAMES
    assert extractor.frames and len(extractor.frames) == len(_VARIANTS) * _CLEF_FRAMES
    for call in clef.calls:
        assert call["questions"] == _CLEF_QUESTIONS_CONFIG
        assert call["png"] == _PNG
    clef_done = [item for item in _supplier_items(data_dir, "done") if item.step_id == "clef"]
    assert len(clef_done) == 4
    for item in clef_done:
        assert item.outputs["verdict"] is True
        assert item.outputs["scores"] == dict.fromkeys(_CLEF_QUESTIONS, 0.0)

    stashed = _run_local(data_dir, registry, "stash")
    assert stashed.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert sorted(item.step_id for item in _supplier_items(data_dir, "done")) == sorted(
        ["comfy", "download", "patch", "server", "check", "clef", "stash"] * 4
    )
    assert _supplier_items(data_dir, "queued") == []
    assert _supplier_items(data_dir, "failed") == []
    assert _supplier_items(data_dir, "rejected") == []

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
        raw_id = hashlib.sha256(f"{_SUPPLIER_ID}:{name}:refill-000001".encode()).hexdigest()
        relative = f"raw/{_SUPPLIER_ID}/{name}/{raw_id}.mp4"
        assert raw.raw_id == raw_id
        assert raw.content_type == "video"
        assert raw.path == relative
        assert raw.meta == {"prompt_key": name}
        assert (data_dir / relative).read_bytes() == _PAYLOADS[name]
    assert not (data_dir / "content").exists()

    swept = _run_generate(data_dir, registry, provider, journal, now=_sweep_moment())
    assert swept.code() in {"neutral", "idle"}, [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert len(provider.created) == 1
    assert provider.destroyed == ["c1"]
    assert provider.instances == {}
    assert _journal_status(data_dir, "c1") == _GEN.generator_servers.DESTROYED


def _video_file(data_dir: Path) -> Path:
    """Write one downloaded-size video into the supplier work dir."""
    work = data_dir / "work" / "suppliers" / _SUPPLIER_ID
    work.mkdir(parents=True, exist_ok=True)
    path = work / "h3_video_shy_refill-000001.mp4"
    path.write_bytes(_PAYLOADS["shy"])
    return path


def _media_context(data_dir: Path, path: Path) -> CubeContext:
    return CubeContext(data_dir=data_dir, work_dir=path.parent)


@pytest.mark.parametrize(
    ("duration", "accepted"),
    [(4.5, True), (5.5, True), (4.49, False), (5.51, False)],
)
def test_h3_video_check_keeps_inclusive_duration_bounds(
    data_dir: Path,
    duration: float,
    accepted: bool,
) -> None:
    path = _video_file(data_dir)
    cube = CheckCube(probe=_probe(duration=duration))
    result = cube.run(
        [CubeItem(key="refill-000001", inputs={"media": str(path)})],
        _CHECK_CONFIG,
        context=_media_context(data_dir, path),
    )

    outcome = result.outcomes[0]
    expected = CubeOutcomeStatus.OK if accepted else CubeOutcomeStatus.REJECTED
    assert outcome.status is expected, outcome.reason
    if accepted:
        assert outcome.outputs["duration"] == duration
        assert outcome.outputs["media"] == str(path.resolve())
        assert outcome.outputs["width"] == 1080
        assert outcome.outputs["height"] == 1920
        assert outcome.outputs["fps"] == 24.0


@pytest.mark.parametrize(
    "facts",
    [
        {"fps": 25.0},
        {"fps": 23.976},
        {"width": 544},
        {"height": 960},
        {"has_audio": True},
        {"duration": 4.0},
        {"duration": 6.0},
    ],
)
def test_h3_video_check_rejects_wrong_fps_size_audio_or_duration(
    data_dir: Path,
    facts: dict[str, Any],
) -> None:
    path = _video_file(data_dir)
    cube = CheckCube(probe=_probe(**facts))
    result = cube.run(
        [CubeItem(key="refill-000001", inputs={"media": str(path)})],
        _CHECK_CONFIG,
        context=_media_context(data_dir, path),
    )

    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.REJECTED, outcome.reason
    assert outcome.reason


def test_h3_video_clef_scores_equal_to_threshold_are_rejected(data_dir: Path) -> None:
    path = _video_file(data_dir)
    clef = _H3Clef([{"quality": _CLEF_THRESHOLDS["quality"]}])
    cube = ClefCube(transport=clef, extractor=_H3Extractor())
    result = cube.run(
        [CubeItem(key="refill-000001", inputs={"kind": "video", "media": str(path)})],
        _CLEF_CONFIG,
        context=_media_context(data_dir, path),
    )

    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.REJECTED, outcome.reason
    assert outcome.reason and "quality" in outcome.reason
    assert len(clef.calls) == 1


def test_h3_video_clef_rejects_a_defect_on_any_of_twelve_frames(data_dir: Path) -> None:
    path = _video_file(data_dir)
    zeros = dict.fromkeys(_CLEF_QUESTIONS, 0.0)
    answers = [dict(zeros) for _ in range(6)]
    answers.append({"quality": _CLEF_THRESHOLDS["quality"]})
    answers.extend(dict(zeros) for _ in range(5))
    clef = _H3Clef(answers)
    extractor = _H3Extractor()
    cube = ClefCube(transport=clef, extractor=extractor)
    result = cube.run(
        [CubeItem(key="refill-000001", inputs={"kind": "video", "media": str(path)})],
        _CLEF_CONFIG,
        context=_media_context(data_dir, path),
    )

    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.REJECTED, outcome.reason
    assert outcome.reason and outcome.reason.startswith("кадр 7/12")
    assert len(clef.calls) == 7
    assert len(extractor.frames) == 7
    assert all(call["questions"] == _CLEF_QUESTIONS_CONFIG for call in clef.calls)


def test_h3_video_clef_accepts_all_twelve_clean_frames(data_dir: Path) -> None:
    path = _video_file(data_dir)
    clef = _H3Clef()
    extractor = _H3Extractor()
    cube = ClefCube(transport=clef, extractor=extractor)
    result = cube.run(
        [CubeItem(key="refill-000001", inputs={"kind": "video", "media": str(path)})],
        _CLEF_CONFIG,
        context=_media_context(data_dir, path),
    )

    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK, outcome.reason
    assert len(clef.calls) == _CLEF_FRAMES
    assert len(extractor.frames) == _CLEF_FRAMES
    assert outcome.outputs["verdict"] is True
    assert outcome.outputs["scores"] == dict.fromkeys(_CLEF_QUESTIONS, 0.0)


def test_h3_video_patch_jitter_and_seed_are_item_deterministic(data_dir: Path) -> None:
    supplier = _setup_supplier(data_dir)
    step = supplier.variants["shy"].steps[1]
    document = step.inputs["document"]
    context = CubeContext(data_dir=data_dir, work_dir=supplier.directory)

    first = _patched(document, step.config, context=context, key="refill-000001")
    again = _patched(document, step.config, context=context, key="refill-000001")
    other = _patched(document, step.config, context=context, key="refill-000002")

    assert first == again
    assert first["2"]["inputs"]["prompt"] == _PROMPTS["shy"]
    assert other["2"]["inputs"]["prompt"] == _PROMPTS["shy"]
    lengths = set()
    for index in range(1, 13):
        key = f"refill-{index:06d}"
        patched = _patched(document, step.config, context=context, key=key)
        length = patched["2"]["inputs"]["length"]
        assert _LENGTH_MIN <= length <= _LENGTH_MAX
        lengths.add(length)
    assert len(lengths) > 1, "джиттер длины должен зависеть от ключа"

    key = "refill-000001"
    assert seed_in_range(key, _SAMPLE_STAGE, variant_id="shy") != seed_in_range(
        "refill-000002", _SAMPLE_STAGE, variant_id="shy"
    )
    assert seed_in_range(key, _SAMPLE_STAGE, variant_id="shy") != seed_in_range(
        key, _SAMPLE_STAGE, variant_id="home"
    )
    assert 1 <= seed_in_range(key, _SAMPLE_STAGE) <= 2**48 - 1


def test_h3_video_two_keys_of_one_variant_get_distinct_files_and_raw_ids(
    data_dir: Path,
) -> None:
    supplier = _setup_supplier(data_dir)
    remote = _Remote(data_dir)
    provider = _H3Provider()
    comfy = _H3Comfy(remote, provider)
    shell = _H3Shell(remote, provider)
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    registry = _registry(data_dir, provider, journal, comfy, shell)
    _prepare_comfy_queue(data_dir, supplier, registry, provider, journal)

    assert _run_generate(data_dir, registry, provider, journal).code() == "done"
    _enqueue_step(data_dir, "shy", "server", key="refill-000002")
    assert _run_generate(data_dir, registry, provider, journal).code() == "done"
    assert _run_local(data_dir, registry, "patch").code() == "done"
    assert _run_generate(data_dir, registry, provider, journal).code() == "done"

    work = data_dir / "work" / "suppliers" / _SUPPLIER_ID
    first = work / "h3_video_shy_refill-000001.mp4"
    second = work / "h3_video_shy_refill-000002.mp4"
    assert first.is_file() and second.is_file()
    assert first != second
    assert first.read_bytes() == second.read_bytes() == _PAYLOADS["shy"]

    assert _run_local(data_dir, registry, "check").code() == "done"
    assert _run_llm(data_dir, registry).code() == "done"
    assert _run_local(data_dir, registry, "stash").code() == "done"

    connection = _connection(data_dir)
    try:
        raw_items = raw_pool_db.list_raw_items(
            connection,
            supplier_id=_SUPPLIER_ID,
            supplier_variant_id="shy",
        )
    finally:
        connection.close()
    assert len(raw_items) == 2
    assert len({raw.raw_id for raw in raw_items}) == 2
    expected = {
        f"raw/{_SUPPLIER_ID}/shy/"
        f"{hashlib.sha256(f'{_SUPPLIER_ID}:shy:{key}'.encode()).hexdigest()}.mp4"
        for key in ("refill-000001", "refill-000002")
    }
    assert {raw.path for raw in raw_items} == expected
    for raw in raw_items:
        assert (data_dir / raw.path).read_bytes() == _PAYLOADS["shy"]


def test_h3_video_lost_lease_is_replaced_and_destroyed_after_download(
    data_dir: Path,
) -> None:
    supplier = _setup_supplier(data_dir)
    remote = _Remote(data_dir)
    provider = _H3Provider()
    comfy = _H3Comfy(remote, provider)
    shell = _H3Shell(remote, provider)
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    registry = _registry(data_dir, provider, journal, comfy, shell)
    _prepare_comfy_queue(data_dir, supplier, registry, provider, journal)

    old_key = data_dir / "ssh" / "c1.key"
    assert old_key.is_file()
    provider.instances.pop("c1")

    lost = _run_generate(data_dir, registry, provider, journal)

    assert lost.code() == "retry", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert len(provider.created) == 1
    assert provider.instances == {}
    assert _journal_status(data_dir, "c1") == _GEN.generator_servers.LOST
    assert comfy.submitted == []

    recovered = _run_generate(data_dir, registry, provider, journal)

    assert recovered.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert len(provider.created) == 2
    assert set(provider.instances) == {"c2"}
    assert provider.created[1]["env"]["SSH_PUBLIC_KEY"] == _FAKE_PUBLIC_KEY
    assert (data_dir / "ssh" / "c2.key").is_file()
    assert _journal_status(data_dir, "c2") == _GEN.generator_servers.READY
    assert len(_submitted(comfy, "MiniMaxH3ImageToVideo")) == 4
    assert len(_submitted(comfy, "SaveVideo")) == 4
    assert provider.destroyed == []
    assert {item.step_id for item in _supplier_items(data_dir, "queued")} == {"check"}

    assert _run_local(data_dir, registry, "check").code() == "done"
    assert _run_llm(data_dir, registry).code() == "done"
    stashed = _run_local(data_dir, registry, "stash")

    assert stashed.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert provider.destroyed == []

    swept = _run_generate(data_dir, registry, provider, journal, now=_sweep_moment())

    assert swept.code() in {"neutral", "idle"}
    assert provider.destroyed == ["c2"]
    assert provider.instances == {}
    assert _journal_status(data_dir, "c2") == _GEN.generator_servers.DESTROYED


def test_h3_video_comfy_retry_readopts_the_same_lease(data_dir: Path) -> None:
    supplier = _setup_supplier(data_dir)
    remote = _Remote(data_dir)
    provider = _H3Provider()
    comfy = _H3Comfy(
        remote,
        provider,
        sample_errors=[_GEN.ComfyError("ComfyUI: ошибка HTTP 503") for _ in range(12)],
    )
    shell = _H3Shell(remote, provider)
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    registry = _registry(data_dir, provider, journal, comfy, shell)
    _prepare_comfy_queue(data_dir, supplier, registry, provider, journal)

    retried = _run_generate(data_dir, registry, provider, journal, step="comfy")

    assert retried.code() == "retry", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert len(provider.created) == 1
    assert set(provider.instances) == {"c1"}
    assert (data_dir / "ssh" / "c1.key").is_file()
    assert provider.destroyed == []
    queued = [item for item in _supplier_items(data_dir, "queued") if item.step_id == "comfy"]
    assert len(queued) == 4
    assert all(item.reason and "503" in item.reason for item in queued)

    recovered = _run_generate(data_dir, registry, provider, journal, step="comfy")

    assert recovered.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert len(provider.created) == 1
    assert set(provider.instances) == {"c1"}
    assert {item.step_id for item in _supplier_items(data_dir, "queued")} == {"download"}

    downloaded = _run_generate(data_dir, registry, provider, journal, step="download")

    assert downloaded.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert provider.destroyed == []
    assert set(provider.instances) == {"c1"}
    assert {item.step_id for item in _supplier_items(data_dir, "queued")} == {"check"}

    assert _run_local(data_dir, registry, "check").code() == "done"
    assert _run_llm(data_dir, registry).code() == "done"
    assert _run_local(data_dir, registry, "stash").code() == "done"
    swept = _run_generate(data_dir, registry, provider, journal, now=_sweep_moment())

    assert swept.code() in {"neutral", "idle"}
    assert provider.destroyed == ["c1"]
    assert provider.instances == {}


def _prepare_comfy_queue(
    data_dir: Path,
    supplier: Any,
    registry: Any,
    provider: Any,
    journal: Any,
) -> None:
    """Refill, rent one retained server and run the local patch tick."""
    connection = _connection(data_dir)
    try:
        assert run_supplier_refill(connection, data_dir, suppliers=[supplier], now=_NOW) == 4
    finally:
        connection.close()
    server_tick = _run_generate(data_dir, registry, provider, journal)
    assert server_tick.code() == "done"
    assert len(provider.created) == 1
    assert set(provider.instances) == {"c1"}
    patch_tick = _run_local(data_dir, registry, "patch")
    assert patch_tick.code() == "done"
    assert {item.step_id for item in _supplier_items(data_dir, "queued")} == {"comfy"}


def test_h3_video_repeated_variant_does_not_adopt_previous_sample(
    data_dir: Path,
) -> None:
    supplier = _setup_supplier(data_dir)
    remote = _Remote(data_dir)
    provider = _H3Provider()
    comfy = _H3Comfy(remote, provider)
    shell = _H3Shell(remote, provider)
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    registry = _registry(data_dir, provider, journal, comfy, shell)
    _prepare_comfy_queue(data_dir, supplier, registry, provider, journal)

    first = _run_generate(data_dir, registry, provider, journal)
    assert first.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert _run_local(data_dir, registry, "check").code() == "done"
    assert _run_llm(data_dir, registry).code() == "done"
    assert _run_local(data_dir, registry, "stash").code() == "done"
    assert len(_submitted(comfy, "SaveVideo")) == 4
    assert len(comfy.history_all()) == 8

    _enqueue_step(data_dir, "shy", "server", key="refill-000002")
    second_server = _run_generate(data_dir, registry, provider, journal)
    assert second_server.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert _run_local(data_dir, registry, "patch").code() == "done"

    second = _run_generate(data_dir, registry, provider, journal)
    assert second.code() == "done", [
        (item.step_id, item.status, item.reason) for item in _supplier_items(data_dir)
    ]
    assert _run_local(data_dir, registry, "check").code() == "done"
    assert _run_llm(data_dir, registry).code() == "done"
    assert _run_local(data_dir, registry, "stash").code() == "done"

    samples = _submitted(comfy, "SaveVideo")
    assert len(samples) == 5
    history_samples = [
        entry
        for entry in comfy.history_all().values()
        if "RandomNoise" in {node["class_type"] for node in entry["prompt"][2].values()}
    ]
    assert len(history_samples) == 5
    assert {entry["prompt"][3]["content_factory_item"] for entry in history_samples} == {
        "refill-000001",
        "refill-000002",
    }


def test_h3_video_sample_without_transition_is_rejected(data_dir: Path) -> None:
    remote = _Remote(data_dir)
    provider = _H3Provider(instances={"c1": _live_instance()})
    comfy = _H3Comfy(remote, provider)
    shell = _H3Shell(remote, provider)
    sample = _sample_graph("shy")
    cube = ComfyCube(_GEN._settings(data_dir), transport=comfy, shell=shell)
    config = {"stages": [{"graph": sample, "outputs": {"video": "15"}}]}
    context = CubeContext(data_dir=data_dir, work_dir=data_dir / "work")
    result = cube.run(
        [CubeItem(key="item-1", inputs={"server": _server_link(data_dir)})],
        config,
        context=context,
    )
    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason and "400" in outcome.reason
    assert comfy.submitted == []


def test_h3_video_sample_with_transition_moves_encode_files(data_dir: Path) -> None:
    remote = _Remote(data_dir)
    provider = _H3Provider(instances={"c1": _live_instance()})
    comfy = _H3Comfy(remote, provider)
    shell = _H3Shell(remote, provider)
    (remote.output / f"{_ENCODE_PREFIX}_00001_.safetensors").write_bytes(b"encode")
    (remote.output / f"{_LATENT_PREFIX}_00001_.latent").write_bytes(b"encode")
    sample = _sample_graph("shy")
    cube = ComfyCube(_GEN._settings(data_dir), transport=comfy, shell=shell)
    config = {
        "stages": [
            {"graph": sample, "outputs": {"video": "15"}, "transition": _TRANSITION},
        ]
    }
    context = CubeContext(
        data_dir=data_dir,
        work_dir=data_dir / "work",
        state=_CheckpointPort(),
    )
    result = cube.run(
        [CubeItem(key="item-1", inputs={"server": _server_link(data_dir)})],
        config,
        context=context,
    )
    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK, outcome.reason
    assert (remote.embeddings / _CONDITIONING_FILE).is_file()
    assert (remote.input / _LATENT_FILE).is_file()
    assert list(remote.output.iterdir()) == []
    assert comfy.frees == 1
    assert len(comfy.submitted) == 1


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
    remote = _Remote(data_dir)
    provider = _H3Provider(instances={"c1": _live_instance()})
    link = _server_link(data_dir)
    _seed_done_step(data_dir, "shy", "server", {"server": dict(link)}, state={"server": dict(link)})
    _seed_done_step(data_dir, "shy", "patch", {"document": _patched_document("shy")})
    _enqueue_step(data_dir, "shy", "comfy")
    _seed_supplier_journal(data_dir)
    comfy = _GEN._FakeComfy(submit_errors=[_GEN.ComfyError("ComfyUI: ошибка HTTP 400")])
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    shell = _H3Shell(remote, provider)
    registry = _registry(data_dir, provider, journal, comfy, shell)

    report = _run_generate(data_dir, registry, provider, journal, step="comfy")

    assert report.code() in {"failed", "partial"}
    failed = _supplier_items(data_dir, "failed")
    assert len(failed) == 1
    assert failed[0].step_id == "comfy"
    assert failed[0].reason and "400" in failed[0].reason
    assert comfy.submitted == []
    assert provider.destroyed == []
    assert set(provider.instances) == {"c1"}
    assert _supplier_items(data_dir, "queued") == []

    swept = _run_generate(data_dir, registry, provider, journal, now=_sweep_moment())

    assert swept.code() in {"neutral", "idle"}
    assert provider.destroyed == ["c1"]
    assert provider.instances == {}
    assert _journal_status(data_dir, "c1") == _GEN.generator_servers.DESTROYED


def test_h3_video_comfy_empty_result_retries_and_keeps_lease(
    data_dir: Path,
) -> None:
    _setup_supplier(data_dir)
    remote = _Remote(data_dir)
    provider = _H3Provider(instances={"c1": _live_instance()})
    link = _server_link(data_dir)
    _seed_done_step(data_dir, "shy", "server", {"server": dict(link)}, state={"server": dict(link)})
    _seed_done_step(data_dir, "shy", "patch", {"document": _patched_document("shy")})
    _enqueue_step(data_dir, "shy", "comfy")
    _seed_supplier_journal(data_dir)
    comfy = _H3Comfy(remote, provider, sample_outputs={})
    journal = _GEN.ServerJournal(data_dir / DB_DIR / DB_FILENAME)
    shell = _H3Shell(remote, provider)
    registry = _registry(data_dir, provider, journal, comfy, shell)

    report = _run_generate(data_dir, registry, provider, journal, step="comfy")

    assert report.code() == "retry"
    queued = _supplier_items(data_dir, "queued")
    assert len(queued) == 1
    assert queued[0].step_id == "comfy"
    assert queued[0].reason and "стадия 2" in queued[0].reason
    assert _supplier_items(data_dir, "failed") == []
    assert provider.destroyed == []
    assert set(provider.instances) == {"c1"}
    assert (data_dir / "ssh" / "c1.key").is_file()
    assert comfy.frees == 1


def test_h3_video_comfy_timeout_returns_retry(data_dir: Path) -> None:
    sample = _sample_graph("shy")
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
        [CubeItem(key="item-1", inputs={"server": _server_link(data_dir)})],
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
        key_store=SshKeyStore(data_dir / "ssh", keygen=_fake_keygen),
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
    assert provider.created[0]["env"]["SSH_PUBLIC_KEY"] == _FAKE_PUBLIC_KEY
    assert provider.destroyed == ["c1"]
    assert provider.instances == {}
    assert list((data_dir / "ssh").glob("*")) == []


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
