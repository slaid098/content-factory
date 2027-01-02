"""Integration proof of the dating/profile_1 channel-53 recipe fixture.

The fixture under ``fixtures/dating_profile_53`` is the canonical source copied
into ``app_data/profiles/dating/profile_1`` by the deployment. It is a
recipe-only shorts profile: claim H3 video raw, Clef check before any text,
rotating text bank, style-53 overlay with nine-track music rotation, sidecar
and stock publication.

The full-chain test starts from a raw-pool item and walks the real worker ticks
(claim, Clef, texts, overlay, sidecar, publish) with injected LLM, media and
ffmpeg ports. No Vast.ai account, ComfyUI server, GPU or network LLM is
contacted, and the real ``app_data`` directory is never touched.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from PIL import Image, ImageFont

from content_factory.config.settings import GeneratorSettings, get_settings
from content_factory.constants import CONTENT_DIR
from content_factory.db import raw_pool as raw_pool_db
from content_factory.db.item_queries import list_items
from content_factory.exceptions.generator import ProfileError
from content_factory.flows.llm_tick import flow as llm_module
from content_factory.flows.local_tick import flow as local_module
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcomeStatus,
    WorkType,
)
from content_factory.schemas.profiles.registry import PipelineBlock, ProductionMethod, ProfileType
from content_factory.services.cubes import (
    ClaimCube,
    ClefCube,
    OverlayCube,
    PublishCube,
    SidecarCube,
)
from content_factory.services.cubes._local import VideoFacts
from content_factory.services.cubes._texts_bank import parse_bank
from content_factory.services.cubes.recipe import plan_variants, read_variants
from content_factory.services.cubes.runner import EnqueueItem, enqueue_items
from content_factory.services.cubes.texts import TextsCube
from content_factory.services.cubes.texts import _parse_config as parse_texts_config
from content_factory.services.profiles import get_profile
from content_factory.services.profiles.registry import index_profile
from content_factory.services.steps import service as step_service
from content_factory.services.steps.catalog import profile_variants
from content_factory.services.suppliers import get_supplier
from content_factory.utils.profiles import (
    read_profile_delivery,
    read_profile_identity,
)

_FIXTURES = Path(__file__).parent / "fixtures" / "dating_profile_53"
_SUPPLIER_FIXTURES = Path(__file__).parent / "fixtures" / "h3_video"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_PROFILE_ID = "dating/profile_1"
_PROFILE_DIRNAME = "profile_1"
_SUPPLIER_ID = "h3_video"
_VARIANT = "video"
_STEPS = ("claim", "clef", "texts", "overlay", "sidecar", "publish")
_CUBES = ("claim", "clef", "texts", "overlay", "sidecar", "publish")
_WORK_TYPES = (
    WorkType.LOCAL,
    WorkType.LLM,
    WorkType.LLM,
    WorkType.LOCAL,
    WorkType.LOCAL,
    WorkType.LOCAL,
)
_LEGACY_KEYS = ("content_id", "engine_profile", "generator", "production")
_TITLE = "Давай знакомиться 🥰 Ищу мужчину🤗"
_HASHTAGS = ("#знакомства", "#новыйпарень", "#ищумужа")
_AUDIO = (
    "Aruba_Aruba.mp3",
    "Ode to Loneliness_Ode to Loneliness.mp3",
    "Our Journey_Our Journey.mp3",
    "I'll Take You to My Heart_I'll Take You to My Heart.mp3",
    "Staring at the Night Sky_Staring at the Night Sky.mp3",
    "Dim The Lights_Dim The Lights.mp3",
    "Majestic_Majestic.mp3",
    "Silk_Silk.mp3",
    "The Journey_The Journey.mp3",
)
_SUPPLIER_VARIANTS = ("shy", "attractive", "coquette", "home")
_OUTPUT = "dating_profile_1_53.mp4"
_ROTATION_KEY = "dating_ru_53"
_NOW = datetime(2026, 12, 27, 10, 0, tzinfo=UTC)
_RAW_ID = "raw-1"
_RAW_VARIANT = "home"
_GEN_KEY = "gen-1"
_PROMPT = "девушка танцует на закате"
_MODEL = "h3"
_GRAPH = "h3_video"


def _load_module(name: str, filename: str) -> Any:
    """Load a sibling test module for its tick and registry helpers."""
    path = Path(__file__).with_name(filename)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_TICK = _load_module("_dating_profile_53_tick", "test_tick_flows.py")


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
    """Point the worker at an isolated data dir and silence Telegram alerts."""
    for key in list(os.environ):
        if key.startswith(("OPENAI_", "VAST_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CONTENT_FACTORY_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setenv("GENERATOR_OUTPUT_DIR", str(tmp_path / "generated"))
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_TOKEN", "delivery-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("GENERATOR_MODEL", "writer-model")
    monkeypatch.setenv("GENERATOR_CLEF_MODEL", "clef-model")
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


def _connection(data_dir: Path) -> Any:
    return _TICK._connection(data_dir)


def _profile_dir(data_dir: Path) -> Path:
    return data_dir / "profiles" / "dating" / _PROFILE_DIRNAME


def _write_audio(profile_dir: Path) -> None:
    """Materialize the nine approved tracks the fixture references."""
    folder = profile_dir / "audio"
    folder.mkdir(parents=True, exist_ok=True)
    for name in _AUDIO:
        (folder / name).write_bytes(b"music")


def _materialize_profile(data_dir: Path) -> Path:
    """Copy the canonical fixture into the data dir and index the profile."""
    profile_dir = _profile_dir(data_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)
    for path in _FIXTURES.iterdir():
        if path.is_dir():
            shutil.copytree(path, profile_dir / path.name)
        else:
            shutil.copy2(path, profile_dir / path.name)
    _write_audio(profile_dir)
    index_profile(data_dir, _PROFILE_ID)
    return profile_dir


def _profile_data() -> dict[str, Any]:
    return yaml.safe_load((_FIXTURES / "profile.yaml").read_text(encoding="utf-8"))


def _json_file(name: str) -> Any:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


def _walk_mapping(value: Any) -> Iterator[Any]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield key
            yield from _walk_mapping(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _walk_mapping(item)


def _step_refs(value: Any) -> Iterator[str]:
    """Yield every ``$step`` reference of resolved step inputs."""
    if isinstance(value, Mapping):
        if "$step" in value:
            reference = value["$step"]
            assert isinstance(reference, str)
            yield reference
        else:
            for item in value.values():
                yield from _step_refs(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _step_refs(item)


def _items(data_dir: Path, status: str | None = None) -> list[Any]:
    connection = _connection(data_dir)
    try:
        return list_items(connection, _PROFILE_ID, status=status)
    finally:
        connection.close()


def _single(data_dir: Path, step: str, status: str) -> Any:
    rows = _items(data_dir, status)
    matching = [row for row in rows if row.step_id == step]
    assert len(matching) == 1, [(row.step_id, row.status, row.reason) for row in _items(data_dir)]
    return matching[0]


def _queued_steps(data_dir: Path) -> list[str]:
    return sorted(row.step_id for row in _items(data_dir, "queued"))


def _enqueue_first_step(data_dir: Path) -> None:
    profile = get_profile(data_dir, _PROFILE_ID)
    connection = _connection(data_dir)
    try:
        enqueue_items(
            connection,
            profile.id,
            list(profile_variants(profile)),
            [EnqueueItem(item_key="item-1", inputs={})],
            _NOW,
        )
    finally:
        connection.close()


def _seed_raw(data_dir: Path) -> None:
    source = data_dir / "raw" / _SUPPLIER_ID / _RAW_VARIANT / f"{_RAW_ID}.mp4"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"source video")
    connection = _connection(data_dir)
    try:
        raw_pool_db.insert_raw_item(
            connection,
            raw_id=_RAW_ID,
            supplier_id=_SUPPLIER_ID,
            variant_id=_RAW_VARIANT,
            content_type="video",
            path=f"raw/{_SUPPLIER_ID}/{_RAW_VARIANT}/{_RAW_ID}.mp4",
            meta={
                "prompt_key": _RAW_VARIANT,
                "prompt": _PROMPT,
                "model": _MODEL,
                "graph": _GRAPH,
            },
            now=_NOW,
        )
        connection.commit()
    finally:
        connection.close()


def _setup_chain(data_dir: Path) -> None:
    """Prepare the profile, one raw video and the first queued item."""
    _materialize_profile(data_dir)
    _seed_raw(data_dir)
    _enqueue_first_step(data_dir)
    work = data_dir / "work" / "dating" / _PROFILE_DIRNAME
    work.mkdir(parents=True, exist_ok=True)
    (work / "Montserrat-Black.ttf").write_bytes(b"fake font")


def _seed_generation(data_dir: Path) -> None:
    """Attach a planned video and its rented server to the seeded raw item."""
    connection = _connection(data_dir)
    try:
        connection.execute(
            """
            INSERT INTO gen_servers (id, gpu, status, rented_at, price_per_hour)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("srv-1", "RTX 5090", "killed", _NOW.isoformat(), 1.0),
        )
        connection.execute(
            """
            INSERT INTO gen_videos
                (key, order_id, supplier_id, variant_id, prompt_key, seed,
                 length_frames, status, attempts, server_id, raw_id, created_at,
                 submitted_at, generation_started_at, generation_finished_at,
                 downloaded_at, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _GEN_KEY,
                "order-1",
                _SUPPLIER_ID,
                _RAW_VARIANT,
                _RAW_VARIANT,
                424242,
                120,
                "checked_ok",
                1,
                "srv-1",
                _RAW_ID,
                _NOW.isoformat(),
                _NOW.isoformat(),
                _NOW.isoformat(),
                _NOW.isoformat(),
                _NOW.isoformat(),
                _NOW.isoformat(),
            ),
        )
        connection.commit()
    finally:
        connection.close()


class _ClefTransport:
    """Clef port returning scripted scores and recording every frame."""

    def __init__(self, answers: list[Mapping[str, float]]) -> None:
        self._answers = answers
        self.calls: list[dict[str, Any]] = []

    def scores(
        self,
        png: bytes,
        questions: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, float]:
        self.calls.append({"png": png, "questions": dict(questions)})
        index = min(len(self.calls) - 1, len(self._answers) - 1)
        return dict(self._answers[index])


class _Extractor:
    """ffprobe/ffmpeg media port returning a fixed short video."""

    def probe(self, path: Path, *, timeout: float) -> float:
        assert path.is_file()
        return 5.0

    def frame_png(self, path: Path, seconds: float, *, timeout: float) -> bytes:
        assert path.is_file()
        assert 0 <= seconds <= 5.0
        return _PNG


class _LlmTransport:
    """Text model port returning one scripted answer and recording payloads."""

    def __init__(self, answer: str) -> None:
        self._answer = answer
        self.payloads: list[dict[str, Any]] = []

    def complete(self, payload: dict[str, Any]) -> str:
        self.payloads.append(payload)
        return self._answer


class _FakeFfmpeg:
    """ffmpeg port recording the command and writing the output bytes."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str]) -> subprocess.CompletedProcess[bytes]:
        self.commands.append(list(command))
        Path(command[-1]).write_bytes(b"rendered video")
        return subprocess.CompletedProcess(command, 0, b"", b"")


def _font_loader(_source: str | Path, size: float) -> Any:
    return ImageFont.load_default(size=max(1, int(round(size))))


def _facts() -> VideoFacts:
    return VideoFacts(
        duration=5.0,
        width=1080,
        height=1920,
        has_video=True,
        has_audio=True,
    )


_BUFFER = io.BytesIO()
Image.new("RGB", (2, 2), (10, 20, 30)).save(_BUFFER, format="PNG")
_PNG = _BUFFER.getvalue()


def _clef_answers(*, reject: bool = False) -> list[dict[str, float]]:
    config = _json_file("clef_questions.json")
    scores = dict.fromkeys(config["questions"], 0.1)
    if reject:
        scores["anatomy"] = 0.95
    return [scores]


def _paraphrase(source: str) -> str:
    """Return a valid paraphrase that differs from every bank text."""
    return f"Мой вариант. {source}"


def _llm_answer() -> str:
    bank = _json_file("texts_bank.json")
    batch = bank["texts"][:10]
    return json.dumps(
        [{"id": entry["id"], "text": _paraphrase(entry["text"])} for entry in batch],
        ensure_ascii=False,
    )


def _generator_settings() -> GeneratorSettings:
    """Build the generator settings without reading the process environment."""
    return GeneratorSettings(
        OPENAI_BASE_URL="http://llm.test/v1",
        OPENAI_API_KEY="test-key",
        model="writer-model",
        judge_model="judge-model",
        clef_model="clef-model",
    )


def _registry(
    data_dir: Path,
    *,
    clef: _ClefTransport,
    llm: _LlmTransport,
    ffmpeg: _FakeFfmpeg,
) -> Any:
    """Build a registry of real cubes with injected external ports."""
    settings = _generator_settings()
    cubes = (
        ClaimCube(),
        ClefCube(settings=settings, transport=clef, extractor=_Extractor()),
        TextsCube(settings=settings, transport=llm),
        OverlayCube(
            probe=lambda _path, timeout=None: _facts(),
            ffmpeg=ffmpeg,
            font_loader=_font_loader,
        ),
        SidecarCube(),
        PublishCube(),
    )
    return _TICK._registry(*cubes)


def _tick_local(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    registry: Any,
    step: str,
) -> str:
    monkeypatch.setattr(local_module, "default_registry", lambda: registry)
    return str(local_module.local_tick.fn(scheduled_tick=False, profile=_PROFILE_ID, step=step))


def _tick_llm(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    registry: Any,
    step: str,
) -> str:
    del data_dir
    monkeypatch.setattr(llm_module, "default_registry", lambda: registry)
    return str(llm_module.llm_tick.fn(scheduled_tick=False, profile=_PROFILE_ID, step=step))


def _content_files(data_dir: Path) -> list[Path]:
    content = data_dir / CONTENT_DIR
    if not content.exists():
        return []
    return sorted(path for path in content.rglob("*") if path.is_file())


def _supplier_data() -> dict[str, Any]:
    path = _SUPPLIER_FIXTURES / "suppliers" / _SUPPLIER_ID / "supplier.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _materialize_suppliers(data_dir: Path) -> None:
    """Copy the h3_video supplier fixture into the data dir."""
    source = _SUPPLIER_FIXTURES / "suppliers"
    target = data_dir / "suppliers"
    target.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, target, dirs_exist_ok=True)


def test_dating_profile_53_fixture_is_recipe_only_and_clean(tmp_path: Path) -> None:
    """The fixture is the canonical recipe-only config of channel 53."""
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

    data = _profile_data()
    keys = set(_walk_mapping(data))
    for legacy in _LEGACY_KEYS:
        assert legacy not in keys

    identity = read_profile_identity(data, _PROFILE_ID)
    assert identity.profile_type is ProfileType.SHORTS
    assert identity.method is ProductionMethod.GENERATION
    assert identity.pipeline == (
        PipelineBlock.GENERATION,
        PipelineBlock.TEXT,
        PipelineBlock.ASSEMBLY,
    )
    assert data["language"] == "ru"
    assert data["niche"] == "dating"
    assert data["audio_dir"] == "audio"

    delivery = read_profile_delivery(data, _PROFILE_ID)
    assert delivery.title.mode.value == "fixed"
    assert delivery.title.value == _TITLE
    assert delivery.title.model is None
    assert delivery.title.rules is None
    assert delivery.hashtags == _HASHTAGS

    profile_dir = _materialize_profile(tmp_path)
    variants = read_variants(data, profile_dir)
    assert [(variant.id, variant.type) for variant in variants] == [(_VARIANT, ContentType.VIDEO)]
    plan = plan_variants(variants)[0]
    assert [step.id for step in plan.steps] == list(_STEPS)
    assert [step.cube for step in plan.steps] == list(_CUBES)
    assert [step.work_type for step in plan.steps] == list(_WORK_TYPES)

    order = {step.id: index for index, step in enumerate(plan.steps)}
    for step in plan.steps:
        for reference in _step_refs(step.inputs):
            assert reference in order, (step.id, reference)
            assert order[reference] < order[step.id], (step.id, reference)

    steps = {step.id: step for step in plan.steps}
    assert steps["claim"].config == {"supplier": _SUPPLIER_ID}
    assert steps["claim"].inputs == {}
    assert steps["clef"].inputs == {
        "kind": "video",
        "media": {"$step": "claim", "output": "media"},
    }
    clef_config = _json_file("clef_questions.json")
    assert steps["clef"].config == clef_config
    assert steps["clef"].config["frames"] == 12
    assert set(steps["clef"].config["thresholds"]) == set(clef_config["questions"])

    texts_config = parse_texts_config(steps["texts"].config)
    assert texts_config.batch_size == 10
    assert texts_config.history_window == 30
    assert texts_config.checks.min_lines == 4
    assert texts_config.checks.max_lines == 6
    assert texts_config.checks.max_emoji == 2
    assert texts_config.checks.first_person is True
    bank_data = _json_file("texts_bank.json")
    assert steps["texts"].inputs == {"bank": bank_data}
    bank = parse_bank(steps["texts"].inputs["bank"], texts_config.checks)
    assert len(bank.sources) == 30
    assert bank.rejected == ()
    assert len({source.source_id for source in bank.sources}) == 30

    overlay = steps["overlay"]
    assert overlay.inputs == {
        "media": {"$step": "claim", "output": "media"},
        "title": {"$step": "texts", "output": "text"},
        "punch": "Напиши мне 💌",
    }
    style = _json_file("overlay_style.json")
    assert overlay.config["style"] == style
    assert style["font"] == "Montserrat-Black.ttf"
    assert style["blocks"][0]["template"] == "{title}"
    assert style["blocks"][1]["template"] == "{punch}"
    assert overlay.config["output"] == _OUTPUT
    tracks = overlay.config["audio_tracks"]
    assert [Path(track).name for track in tracks] == list(_AUDIO)
    assert all(Path(track).is_file() for track in tracks)
    assert overlay.config["audio_rotation"] == _ROTATION_KEY
    assert overlay.config["format"] == {
        "width": 1080,
        "height": 1920,
        "crop": "crop",
        "fps": 24,
        "start": 0,
        "duration": 5.2,
        "crf": 18,
        "preset": "fast",
    }
    assert overlay.config["audio"] == {
        "mode": "music",
        "volume": 0.35,
        "fade_in": 0.5,
        "loop": True,
        "codec": "aac",
        "bitrate": "128k",
    }

    sidecar = steps["sidecar"]
    assert sidecar.inputs["media"] == {"$step": "overlay", "output": "media"}
    assert sidecar.inputs["text"] == {"$step": "texts", "output": "text"}
    assert sidecar.config == {
        "fields": {
            "type": "video",
            "language": "ru",
            "title": _TITLE,
            "hashtags": list(_HASHTAGS),
        }
    }
    publish = steps["publish"]
    assert publish.inputs == {
        "media": {"$step": "overlay", "output": "media"},
        "sidecar": {"$step": "sidecar", "output": "sidecar"},
    }
    assert publish.config == {
        "type": "video",
        "niche": "dating",
        "language": "ru",
        "profile_id": _PROFILE_ID,
    }

    supplier_data = _supplier_data()
    assert supplier_data["target"] >= 1
    assert 0 <= supplier_data["refill_at"] < supplier_data["target"]
    supplier_variants = supplier_data["recipe"]["variants"]
    assert set(supplier_variants) == set(_SUPPLIER_VARIANTS)
    for name in _SUPPLIER_VARIANTS:
        assert supplier_variants[name]["type"] == "video"
    _materialize_suppliers(tmp_path)
    supplier = get_supplier(tmp_path, _SUPPLIER_ID)
    assert set(supplier.variants) == set(_SUPPLIER_VARIANTS)

    context = CubeContext(data_dir=tmp_path, work_dir=tmp_path / "work")
    settings = _generator_settings()
    real_cubes: dict[str, Any] = {
        "claim": ClaimCube(),
        "clef": ClefCube(settings=settings, transport=_ClefTransport(_clef_answers())),
        "texts": TextsCube(settings=settings, transport=_LlmTransport(_llm_answer())),
        "overlay": OverlayCube(font_loader=_font_loader),
        "sidecar": SidecarCube(),
        "publish": PublishCube(),
    }
    for step in plan.steps:
        result = real_cubes[step.cube].run([], step.config, context=context)
        assert result.outcomes == ()


def test_dating_profile_53_full_chain_publishes_style53_and_title(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """claim -> clef -> texts -> overlay -> sidecar -> publish on real ticks."""
    _setup_chain(data_dir)
    _seed_generation(data_dir)
    clef = _ClefTransport(_clef_answers())
    llm = _LlmTransport(_llm_answer())
    ffmpeg = _FakeFfmpeg()
    registry = _registry(data_dir, clef=clef, llm=llm, ffmpeg=ffmpeg)

    assert _tick_local(data_dir, monkeypatch, registry, "claim") == "done"
    claim = _single(data_dir, "claim", "done")
    assert claim.outputs["supplier_id"] == _SUPPLIER_ID
    assert claim.outputs["variant_id"] == _RAW_VARIANT
    assert claim.outputs["type"] == "video"
    assert _queued_steps(data_dir) == ["clef"]

    assert _tick_llm(data_dir, monkeypatch, registry, "clef") == "done"
    clef_row = _single(data_dir, "clef", "done")
    assert clef_row.outputs["verdict"] is True
    assert set(clef_row.outputs["scores"]) == set(_json_file("clef_questions.json")["questions"])
    assert len(clef.calls) == 12
    assert _queued_steps(data_dir) == ["texts"]

    assert _tick_llm(data_dir, monkeypatch, registry, "texts") == "done"
    texts_row = _single(data_dir, "texts", "done")
    assert texts_row.outputs["text"] == _paraphrase(
        _json_file("texts_bank.json")["texts"][0]["text"]
    )
    assert len(llm.payloads) == 1
    assert _queued_steps(data_dir) == ["overlay"]

    assert _tick_local(data_dir, monkeypatch, registry, "overlay") == "done"
    overlay_row = _single(data_dir, "overlay", "done")
    media = Path(overlay_row.outputs["media"])
    assert media.name == _OUTPUT
    assert media.read_bytes() == b"rendered video"
    assert len(ffmpeg.commands) == 1
    command = ffmpeg.commands[0]
    joined = ",".join(command)
    first_track = str((_profile_dir(data_dir) / "audio" / _AUDIO[0]).resolve())
    assert first_track in command
    assert command[command.index("-stream_loop") + 1] == "-1"
    audio_filter = command[command.index("-af") + 1]
    assert audio_filter.startswith("volume=0.35,afade=t=in:st=0:d=0.5,atrim=end=5,")
    assert "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920" in joined
    assert "fps=24" in joined
    assert _queued_steps(data_dir) == ["sidecar"]

    assert _tick_local(data_dir, monkeypatch, registry, "sidecar") == "done"
    sidecar_row = _single(data_dir, "sidecar", "done")
    sidecar_path = Path(sidecar_row.outputs["sidecar"])
    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert payload == {
        "type": "video",
        "language": "ru",
        "title": _TITLE,
        "hashtags": list(_HASHTAGS),
        "text": texts_row.outputs["text"],
    }
    assert _queued_steps(data_dir) == ["publish"]

    assert _tick_local(data_dir, monkeypatch, registry, "publish") == "done"
    published = _single(data_dir, "publish", "done")
    published_media = Path(published.outputs["media"])
    published_sidecar = Path(published.outputs["sidecar"])
    assert published_media == data_dir / CONTENT_DIR / "dating" / "ru" / _OUTPUT
    assert published_sidecar == published_media.with_suffix(".json")
    assert published_media.read_bytes() == b"rendered video"
    published_payload = json.loads(published_sidecar.read_text(encoding="utf-8"))
    assert published_payload["title"] == _TITLE
    assert published_payload["hashtags"] == list(_HASHTAGS)
    assert published_payload["text"] == texts_row.outputs["text"]
    assert _items(data_dir, "queued") == []
    assert _items(data_dir, "failed") == []
    assert sorted(row.step_id for row in _items(data_dir, "done")) == sorted(_STEPS)

    connection = _connection(data_dir)
    try:
        assert raw_pool_db.count_claims(connection, _RAW_ID) == 1
        provenance_row = connection.execute(
            """
            SELECT p.* FROM asset_provenance p
            JOIN stock_items s ON s.asset_id = p.asset_id
            WHERE s.path = ?
            """,
            (f"{CONTENT_DIR}/dating/ru/{_OUTPUT}",),
        ).fetchone()
    finally:
        connection.close()

    assert provenance_row is not None
    provenance = json.loads(provenance_row["payload"])
    assert provenance_row["raw_id"] == _RAW_ID
    assert provenance_row["generation_key"] == _GEN_KEY
    assert provenance_row["supplier_id"] == _SUPPLIER_ID
    assert provenance_row["variant_id"] == _RAW_VARIANT
    assert provenance["prompt"] == _PROMPT
    assert provenance["seed"] == 424242
    assert provenance["length_frames"] == 120
    assert provenance["model"] == _MODEL
    assert provenance["graph"] == _GRAPH
    assert provenance["gpu"] == "RTX 5090"
    assert provenance["server_id"] == "srv-1"
    assert provenance["generation_started_at"] == _NOW.isoformat()
    assert provenance["generation_finished_at"] == _NOW.isoformat()
    assert provenance["profile_id"] == _PROFILE_ID
    assert provenance["profile_type"] == "shorts"
    assert provenance["method"] == "generation"
    assert provenance["title"] == _TITLE


def test_dating_profile_53_clef_reject_does_not_publish(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected video stops before texts, overlay and publish."""
    _setup_chain(data_dir)
    clef = _ClefTransport(_clef_answers(reject=True))
    ffmpeg = _FakeFfmpeg()
    registry = _registry(data_dir, clef=clef, llm=_LlmTransport(_llm_answer()), ffmpeg=ffmpeg)

    assert _tick_local(data_dir, monkeypatch, registry, "claim") == "done"
    assert _tick_llm(data_dir, monkeypatch, registry, "clef") == "partial"
    rejected = _single(data_dir, "clef", "rejected")
    assert rejected.reason and "порог" in rejected.reason
    assert _queued_steps(data_dir) == []
    assert _items(data_dir, "failed") == []

    assert _tick_local(data_dir, monkeypatch, registry, "overlay") == "idle"
    assert _tick_local(data_dir, monkeypatch, registry, "publish") == "idle"
    assert ffmpeg.commands == []
    assert _content_files(data_dir) == []
    assert _single(data_dir, "claim", "done").outputs["raw_id"] == _RAW_ID


def test_dating_profile_53_empty_raw_pool_retries_without_failing(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty supplier pool keeps the item queued for the next tick."""
    _materialize_profile(data_dir)
    _enqueue_first_step(data_dir)
    registry = _registry(
        data_dir,
        clef=_ClefTransport(_clef_answers()),
        llm=_LlmTransport(_llm_answer()),
        ffmpeg=_FakeFfmpeg(),
    )

    assert _tick_local(data_dir, monkeypatch, registry, "claim") == "retry"
    claim = _single(data_dir, "claim", "queued")
    assert claim.reason and "no raw items" in claim.reason
    assert _items(data_dir, "failed") == []
    assert _queued_steps(data_dir) == ["claim"]
    assert _content_files(data_dir) == []


def test_dating_profile_53_video_without_title_is_not_published(data_dir: Path) -> None:
    """A video sidecar without a title is rejected before any stock write."""
    _materialize_profile(data_dir)
    work = data_dir / "work" / "dating" / _PROFILE_DIRNAME
    work.mkdir(parents=True, exist_ok=True)
    media = work / _OUTPUT
    media.write_bytes(b"rendered video")
    sidecar = media.with_suffix(".json")
    sidecar.write_text(
        json.dumps(
            {"type": "video", "language": "ru", "text": "текст без названия"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    config = {
        "type": "video",
        "niche": "dating",
        "language": "ru",
        "profile_id": _PROFILE_ID,
    }
    context = CubeContext(data_dir=data_dir, work_dir=work)

    result = PublishCube().run(
        [CubeItem(key="item-1", inputs={"media": str(media), "sidecar": str(sidecar)})],
        config,
        context=context,
    )

    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.FAILED
    assert outcome.reason and "title" in outcome.reason
    assert _content_files(data_dir) == []


@pytest.mark.parametrize("legacy", _LEGACY_KEYS)
def test_dating_profile_53_legacy_keys_are_rejected(tmp_path: Path, legacy: str) -> None:
    """Legacy profile keys never reach the channel-53 loader."""
    data = _profile_data()
    data[legacy] = {}
    profile_dir = _profile_dir(tmp_path)
    profile_dir.mkdir(parents=True)
    (profile_dir / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    _write_audio(profile_dir)
    with pytest.raises(ProfileError, match="legacy"):
        index_profile(tmp_path, _PROFILE_ID)


def test_dating_profile_53_step_markers_stay_inside_the_variant(tmp_path: Path) -> None:
    """A marker to a future step or to another variant is rejected."""
    data = _profile_data()
    profile_dir = _materialize_profile(tmp_path)
    data = _profile_data()
    data["recipe"]["variants"][_VARIANT]["steps"][1]["inputs"]["media"] = {
        "$step": "publish",
        "output": "media",
    }
    with pytest.raises(ProfileError, match="будущий"):
        read_variants(data, profile_dir)

    data = _profile_data()
    data["recipe"]["variants"]["alt"] = {
        "type": "video",
        "steps": [{"id": "alt_claim", "cube": "claim", "config": {"supplier": _SUPPLIER_ID}}],
    }
    data["recipe"]["variants"][_VARIANT]["steps"][1]["inputs"]["media"] = {
        "$step": "alt_claim",
        "output": "media",
    }
    with pytest.raises(ProfileError, match="другого варианта"):
        read_variants(data, profile_dir)


def test_dating_profile_53_file_markers_stay_inside_the_profile(tmp_path: Path) -> None:
    """A ``$file`` outside the profile directory is rejected."""
    profile_dir = _materialize_profile(tmp_path)
    for marker in ("../texts_bank.json", "/etc/passwd", "missing.json"):
        data = _profile_data()
        data["recipe"]["variants"][_VARIANT]["steps"][2]["inputs"]["bank"] = {"$file": marker}
        with pytest.raises(ProfileError, match=r"\$file"):
            read_variants(data, profile_dir)
