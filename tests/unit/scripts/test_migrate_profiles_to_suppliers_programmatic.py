"""Migration of legacy programmatic video profiles to suppliers and recipes."""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from content_factory.config.settings import GeneratorSettings
from content_factory.constants import PROFILES_DIR, SUPPLIERS_DIR
from content_factory.db.connection import connect
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.services.cubes import plan_variants, read_variants
from content_factory.services.cubes.llm import LlmCube
from content_factory.services.cubes.prompts import PromptsCube
from content_factory.services.cubes.runner import EnqueueItem, enqueue_items, run_step_pass
from content_factory.services.cubes.sidecar import SidecarCube
from content_factory.services.suppliers.registry import get_supplier

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "migrate_profiles_to_suppliers.py"
_PROFILE = "dating/video_1"
_SUPPLIER = "sup-dating-video-1"
_TEXT = "Сгенерируй текст ролика."
_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_FORBIDDEN_CUBES = {
    "background",
    "procedural_video",
    "server",
    "comfy",
    "download",
    "stash",
    "uniq",
    "uniq_qc",
}


def _load_cli() -> ModuleType:
    """Load ``scripts/migrate_profiles_to_suppliers.py`` as a module."""
    spec = importlib.util.spec_from_file_location("migrate_profiles_to_suppliers_video", _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load the migration CLI without a PostgreSQL DSN."""
    monkeypatch.delenv("CONTENT_FACTORY_DATABASE_URL", raising=False)
    return _load_cli()


def _legacy_video(**overrides: Any) -> dict[str, Any]:
    """Return a complete legacy programmatic video profile."""
    data: dict[str, Any] = {
        "name": "video_1",
        "profile_type": "shorts",
        "method": "programmatic",
        "pipeline": ["generation", "text", "assembly"],
        "production": [{"producer": "script", "type": "video", "qa": ["clef", "mp4"]}],
        "width": 1080,
        "height": 1920,
        "frames": 48,
        "fps": 24,
        "language": "ru",
        "niche": "dating",
        "font": "arialbd.ttf",
        "text_model": "profile-text-model",
        "size": 0.06,
        "block1_y": 0.62,
        "gap": 0.05,
        "text_color": "#3B2A20",
        "text_bg_color": "#FFF1DC",
        "delivery": {
            "title": {
                "mode": "generated",
                "model": "titles-model",
                "rules": "- Назови ролик коротко.",
            }
        },
    }
    data.update(overrides)
    for key, value in tuple(data.items()):
        if value is None:
            del data[key]
    return data


def _write_profile(
    data_dir: Path,
    profile_id: str = _PROFILE,
    *,
    data: dict[str, Any] | None = None,
    text: str | None = _TEXT,
    font: str | None = "local",
    looks: Any = None,
    audio: Sequence[str] | None = None,
    audio_dir: str = "audio",
) -> Path:
    """Create a legacy video profile directory with its assets."""
    category, name = profile_id.split("/", 1)
    directory = data_dir / PROFILES_DIR / category / name
    (directory / "fonts").mkdir(parents=True, exist_ok=True)
    payload = _legacy_video() if data is None else data
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8"
    )
    if text is not None:
        (directory / "text_prompt.txt").write_text(text, encoding="utf-8")
    if font == "local":
        (directory / "fonts" / "arialbd.ttf").write_bytes(b"font-bytes")
    elif font == "shared":
        shared = data_dir / PROFILES_DIR / "_shared" / "fonts"
        shared.mkdir(parents=True, exist_ok=True)
        (shared / "arialbd.ttf").write_bytes(b"font-bytes")
    if looks is not None:
        (directory / "looks.yaml").write_text(
            yaml.safe_dump(looks, allow_unicode=True), encoding="utf-8"
        )
    if audio is not None:
        folder = directory / audio_dir
        folder.mkdir(parents=True, exist_ok=True)
        for track in audio:
            (folder / track).write_bytes(b"audio-bytes")
    return directory


def _yaml(path: Path) -> dict[str, Any]:
    """Read a YAML file as a mapping."""
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _snapshot(root: Path) -> dict[str, bytes]:
    """Return every file of *root* with its bytes."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _supplier_path(data_dir: Path, supplier_id: str = _SUPPLIER) -> Path:
    """Return the supplier file path of one id."""
    return data_dir / SUPPLIERS_DIR / supplier_id / "supplier.yaml"


def _profile_path(data_dir: Path, profile_id: str = _PROFILE) -> Path:
    """Return the profile file path of one id."""
    category, name = profile_id.split("/", 1)
    return data_dir / PROFILES_DIR / category / name / "profile.yaml"


def _run(cli: ModuleType, data_dir: Path, **kwargs: Any) -> Any:
    """Run the migration function on one data directory."""
    return cli.migrate_profiles_to_suppliers(data_dir=data_dir, **kwargs)


def _variants(profile_path: Path) -> dict[str, Any]:
    """Read the recipe variants of a migrated profile."""
    payload = _yaml(profile_path)
    recipe = payload["recipe"]
    assert isinstance(recipe, dict)
    variants = recipe["variants"]
    assert isinstance(variants, dict)
    return variants


def _step(steps: Sequence[Mapping[str, Any]], step_id: str) -> Mapping[str, Any]:
    """Return one recipe step mapping by id."""
    return next(step for step in steps if step["id"] == step_id)


def _step_of(variant: Any, step_id: str) -> Any:
    """Return one loaded recipe step by id."""
    return next(step for step in variant.steps if step.id == step_id)


def _run_step(
    connection: Any,
    variant: Any,
    step_id: str,
    cube: Any,
    context: CubeContext,
) -> Any:
    """Run one bounded pass of one recipe step."""
    step = _step_of(variant, step_id)
    return run_step_pass(
        connection,
        _PROFILE,
        variant,
        step,
        cube,
        step.config,
        context,
        5,
        _NOW,
    )


class _ClaimCube:
    """Fake claim cube returning one prepared source file."""

    def __init__(self, source: Path) -> None:
        self._source = source
        self.calls: list[tuple[CubeItem, ...]] = []

    @property
    def passport(self) -> CubePassport:
        """Return the fake claim passport."""
        return CubePassport(name="claim", work_type=WorkType.LOCAL, description="fake")

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Return the source as the claimed media of every item."""
        self.calls.append(tuple(items))
        return CubeResult(
            outcomes=tuple(
                CubeOutcome(
                    key=item.key,
                    status=CubeOutcomeStatus.OK,
                    outputs={"media": str(self._source)},
                )
                for item in items
            )
        )


class _OverlayCube:
    """Fake overlay cube recording inputs and writing a media file."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[CubeItem, ...], Mapping[str, Any]]] = []

    @property
    def passport(self) -> CubePassport:
        """Return the fake overlay passport."""
        return CubePassport(name="overlay", work_type=WorkType.LOCAL, description="fake")

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Record the inputs and write a placeholder video."""
        batch = tuple(items)
        self.calls.append((batch, config))
        target = context.work_dir / str(config["output"])
        target.write_bytes(b"overlay-bytes")
        return CubeResult(
            outcomes=tuple(
                CubeOutcome(
                    key=item.key,
                    status=CubeOutcomeStatus.OK,
                    outputs={"media": str(target)},
                )
                for item in items
            )
        )


class _LlmTransport:
    """Fake LLM transport returning one prepared answer."""

    def __init__(self, answer: str) -> None:
        self._answer = answer
        self.payloads: list[Mapping[str, Any]] = []

    def complete(self, payload: Mapping[str, Any]) -> str:
        """Record the request and return the answer."""
        self.payloads.append(payload)
        return self._answer


def _llm_settings() -> GeneratorSettings:
    """Return settings accepted by ``LlmCube`` without a real network call."""
    return GeneratorSettings(
        OPENAI_BASE_URL="http://llm.test/v1",
        OPENAI_API_KEY="fake-openai-key",
        model="writer-model",
        judge_model="judge-model",
    )


def test_dry_run_plans_and_writes_nothing(cli: ModuleType, tmp_path: Path) -> None:
    """A dry-run reports the plan and changes neither files nor the database."""
    _write_profile(tmp_path)
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path)
    assert report.errors == ()
    assert report.exit_code == 0
    result = report.results[0]
    assert result.status == "planned"
    assert result.supplier_id == _SUPPLIER
    assert {action.kind for action in result.actions} == {"supplier", "asset", "profile"}
    assert _snapshot(tmp_path) == before
    assert not (tmp_path / SUPPLIERS_DIR).exists()


def test_apply_writes_video_supplier_and_recipe(cli: ModuleType, tmp_path: Path) -> None:
    """Apply creates a valid video supplier and a recipe-only profile."""
    _write_profile(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    assert supplier.target == 20
    assert supplier.refill_at == 2
    assert list(supplier.variants) == ["main"]
    steps = supplier.variants["main"].steps
    assert [step.cube for step in steps] == ["background", "procedural_video", "stash"]
    assert steps[0].config["style"] == {"name": "night_glass"}
    assert steps[0].config["width"] == 1080
    assert steps[0].config["height"] == 1920
    assert steps[1].config == {"frames": 48, "fps": 24, "width": 1080, "height": 1920}
    assert steps[1].inputs["media"] == {"$step": "background", "output": "media"}
    assert steps[-1].config == {"supplier_id": _SUPPLIER, "type": "video"}

    directory = _profile_path(tmp_path).parent
    payload = _yaml(_profile_path(tmp_path))
    variants = read_variants(payload, directory)
    plan_variants(variants)
    steps = _variants(_profile_path(tmp_path))["main"]["steps"]
    assert [step["cube"] for step in steps] == [
        "claim",
        "llm",
        "prompts",
        "prompts",
        "overlay",
        "llm",
        "sidecar",
        "publish",
    ]
    assert all(step["cube"] not in _FORBIDDEN_CUBES for step in steps)
    assert steps[0]["config"] == {"supplier": _SUPPLIER, "variant": "main"}
    text = steps[1]["config"]
    assert text["model"] == "profile-text-model"
    assert text["system"] == _TEXT
    assert set(text["schema"]) == {"block1", "block2"}
    assert steps[2]["inputs"] == {
        "template": "{block1}",
        "values": {"$step": "text", "output": "data"},
    }
    assert steps[3]["inputs"]["template"] == "{block2}"
    overlay = steps[4]
    assert overlay["config"]["output"] == "dating-video-1_main.mp4"
    assert overlay["config"]["format"] == {
        "width": 1080,
        "height": 1920,
        "crop": "crop",
        "fps": 24,
    }
    assert overlay["config"]["audio"] == {"mode": "silent"}
    assert "audio_input" not in overlay["config"]
    assert overlay["inputs"]["media"] == {"$step": "claim", "output": "media"}
    assert overlay["inputs"]["block1"] == {"$step": "text_block1", "output": "prompt"}
    assert overlay["inputs"]["block2"] == {"$step": "text_block2", "output": "prompt"}
    assert overlay["config"]["style"]["text_bg_color"] == "#FFF1DC"
    assert overlay["config"]["style"]["font"] == str(directory / "fonts" / "arialbd.ttf")
    title = steps[5]["config"]
    assert title["model"] == "titles-model"
    assert title["system"] == "- Назови ролик коротко."
    assert set(title["schema"]) == {"title"}
    sidecar = steps[6]
    assert sidecar["inputs"]["payload"] == {"$step": "title", "output": "data"}
    assert sidecar["config"]["fields"] == {"type": "video", "language": "ru"}
    publish = steps[-1]
    assert publish["config"] == {
        "type": "video",
        "niche": "dating",
        "language": "ru",
        "profile_id": _PROFILE,
        "origin": "generation",
    }
    assert publish["inputs"]["media"] == {"$step": "overlay", "output": "media"}
    assert publish["inputs"]["sidecar"] == {"$step": "sidecar", "output": "sidecar"}
    prompt_asset = directory / "recipe" / "text_prompt.txt"
    assert prompt_asset.read_text(encoding="utf-8") == _TEXT
    for key in ("production", "generator", "engine_profile", "content_id", "checks", "jade"):
        assert key not in payload
    assert payload["profile_type"] == "shorts"
    assert payload["method"] == "programmatic"
    assert payload["theme"] == "dating"
    assert payload["delivery"]["title"]["mode"] == "generated"


def test_runner_builds_blocks_title_and_sidecar(cli: ModuleType, tmp_path: Path) -> None:
    """The migrated recipe renders the blocks and writes a titled video sidecar."""
    directory = _write_profile(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    variant = read_variants(_yaml(_profile_path(tmp_path)), directory)[0]
    work = tmp_path / "work"
    work.mkdir()
    source = work / "source.mp4"
    source.write_bytes(b"source-bytes")
    context = CubeContext(data_dir=tmp_path, work_dir=work)
    claim = _ClaimCube(source)
    overlay = _OverlayCube()
    text_transport = _LlmTransport(
        json.dumps({"block1": "Первый блок", "block2": "Второй блок"}, ensure_ascii=False)
    )
    title_transport = _LlmTransport(json.dumps({"title": "Мой ролик"}, ensure_ascii=False))
    settings = _llm_settings()
    connection = connect(tmp_path / "db" / "db.sqlite3")
    try:
        enqueue_items(connection, _PROFILE, [variant], [EnqueueItem("item-1", {})], _NOW)
        _run_step(connection, variant, "claim", claim, context)
        _run_step(
            connection,
            variant,
            "text",
            LlmCube(settings=settings, transport=text_transport),
            context,
        )
        _run_step(connection, variant, "text_block1", PromptsCube(), context)
        _run_step(connection, variant, "text_block2", PromptsCube(), context)
        _run_step(connection, variant, "overlay", overlay, context)
        _run_step(
            connection,
            variant,
            "title",
            LlmCube(settings=settings, transport=title_transport),
            context,
        )
        _run_step(connection, variant, "sidecar", SidecarCube(), context)
    finally:
        connection.close()

    assert text_transport.payloads[0]["messages"][0]["content"] == _TEXT
    assert title_transport.payloads[0]["messages"][0]["content"] == "- Назови ролик коротко."
    assert overlay.calls
    inputs = overlay.calls[0][0][0].inputs
    assert inputs["block1"] == "Первый блок"
    assert inputs["block2"] == "Второй блок"
    assert inputs["media"] == str(source)
    sidecar = next(work.glob("*.json"))
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    assert payload == {"type": "video", "language": "ru", "title": "Мой ролик"}


def test_multiple_looks_create_variants(cli: ModuleType, tmp_path: Path) -> None:
    """Every look becomes its own supplier and profile variant."""
    _write_profile(
        tmp_path,
        looks={
            "looks": [
                {"id": "night_glass"},
                {
                    "id": "warm",
                    "style": "velvet",
                    "top": "#101010",
                    "bottom": "#202020",
                    "glow": "#303030",
                    "accent": "#404040",
                    "grain": 0.25,
                },
            ]
        },
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    assert list(supplier.variants) == ["night-glass", "warm"]
    styles = {
        variant: supplier.variants[variant].steps[0].config["style"]
        for variant in ("night-glass", "warm")
    }
    assert styles["night-glass"] == {"name": "night_glass"}
    assert styles["warm"] == {
        "name": "velvet",
        "top": "#101010",
        "bottom": "#202020",
        "glow": "#303030",
        "accent": "#404040",
        "grain": 0.25,
    }
    variants = _variants(_profile_path(tmp_path))
    assert list(variants) == ["night-glass", "warm"]
    for variant in ("night-glass", "warm"):
        assert variants[variant]["steps"][0]["config"] == {
            "supplier": _SUPPLIER,
            "variant": variant,
        }
    payload = _yaml(_profile_path(tmp_path))
    plan_variants(read_variants(payload, _profile_path(tmp_path).parent))


def test_look_without_style_uses_look_id(cli: ModuleType, tmp_path: Path) -> None:
    """A look without ``style`` falls back to its id like the legacy renderer."""
    _write_profile(tmp_path, looks={"looks": [{"id": "graphite"}]})
    assert _run(cli, tmp_path, apply=True).errors == ()
    style = get_supplier(tmp_path, _SUPPLIER).variants["graphite"].steps[0].config["style"]
    assert style == {"name": "graphite"}


def test_look_grain_is_clamped(cli: ModuleType, tmp_path: Path) -> None:
    """An out-of-range legacy grain is clamped like the background cube."""
    _write_profile(tmp_path, looks={"looks": [{"id": "velvet", "grain": 5}]})
    assert _run(cli, tmp_path, apply=True).errors == ()
    style = get_supplier(tmp_path, _SUPPLIER).variants["velvet"].steps[0].config["style"]
    assert style["grain"] == 1.0


def test_unexpressible_look_style_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A look style outside the background contract is a profile error."""
    _write_profile(tmp_path, looks={"looks": [{"id": "sunset"}]})
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "background" in report.results[0].errors[0]
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize(
    ("look", "message"),
    [
        ({"id": "velvet", "top": "red"}, "цветом"),
        ({"id": "velvet", "grain": "many"}, "числом"),
        ({"id": "velvet", "grain": True}, "числом"),
        ({"id": "velvet", "grain": 10**400}, "конечным"),
    ],
)
def test_invalid_look_background_fails(
    cli: ModuleType, tmp_path: Path, look: dict[str, Any], message: str
) -> None:
    """A malformed look palette or grain is reported without a write."""
    _write_profile(tmp_path, looks={"looks": [look]})
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert message in report.results[0].errors[0]
    assert not (tmp_path / SUPPLIERS_DIR).exists()


def test_look_variant_ids_collide(cli: ModuleType, tmp_path: Path) -> None:
    """Two looks that slug to one variant id are rejected."""
    _write_profile(
        tmp_path,
        looks={"looks": [{"id": "A B", "style": "velvet"}, {"id": "a-b", "style": "velvet"}]},
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "повтор" in report.results[0].errors[0]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"frames": 1}, "frames"),
        ({"frames": None}, "frames"),
        ({"fps": 0}, "fps"),
        ({"fps": None}, "fps"),
        ({"width": 1081}, "чётным"),
        ({"height": 1081}, "чётным"),
        ({"width": 1}, "чётным"),
        ({"width": None}, "width"),
        ({"height": None}, "height"),
        ({"frames_jitter": 11}, "frames_jitter"),
        ({"frames_jitter": -1}, "frames_jitter"),
        ({"frames_jitter": "0"}, "frames_jitter"),
        ({"frames_jitter": True}, "frames_jitter"),
        ({"generator": {"frames_jitter": 4}}, "frames_jitter"),
    ],
)
def test_invalid_video_params_fail(
    cli: ModuleType, tmp_path: Path, overrides: dict[str, Any], message: str
) -> None:
    """Missing or invalid legacy video parameters are profile errors."""
    _write_profile(tmp_path, data=_legacy_video(**overrides))
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert message in report.results[0].errors[0]
    assert _snapshot(tmp_path) == before


def test_zero_frames_jitter_is_accepted(cli: ModuleType, tmp_path: Path) -> None:
    """A zero frame-count variation keeps the fixed legacy length."""
    _write_profile(tmp_path, data=_legacy_video(frames_jitter=0))
    assert _run(cli, tmp_path, apply=True).errors == ()


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"production": None}, "production"),
        ({"production": [{"producer": "card", "type": "video"}]}, "script"),
        ({"production": [{"producer": "script", "type": "photo"}]}, "type"),
        ({"production": [{"producer": "script", "qa": ["mp4"]}]}, "QA"),
        ({"production": [{"producer": "script", "extra": 1}]}, "лишние"),
        ({"production": [{"producer": "script"}, {"producer": "script"}]}, "ровно один"),
        ({"production": "script"}, "словарём или списком"),
    ],
)
def test_invalid_video_production_fails(
    cli: ModuleType, tmp_path: Path, overrides: dict[str, Any], message: str
) -> None:
    """Production must be one ``script``/``video`` step with legacy QA."""
    _write_profile(tmp_path, data=_legacy_video(**overrides))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert message in report.results[0].errors[0]
    assert not (tmp_path / SUPPLIERS_DIR).exists()


def test_type_and_qa_are_inferred_from_script(cli: ModuleType, tmp_path: Path) -> None:
    """A script step without type and qa defaults to video and clef+mp4."""
    _write_profile(tmp_path, data=_legacy_video(production=[{"producer": "script"}]))
    assert _run(cli, tmp_path, apply=True).errors == ()
    assert get_supplier(tmp_path, _SUPPLIER).variants["main"].id == "main"


def test_video_without_text_pipeline_uses_title_step(cli: ModuleType, tmp_path: Path) -> None:
    """A video without a text card keeps its generated delivery title."""
    _write_profile(
        tmp_path,
        data=_legacy_video(pipeline=["generation", "assembly"]),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    directory = _profile_path(tmp_path).parent
    steps = _variants(_profile_path(tmp_path))["main"]["steps"]
    assert [step["cube"] for step in steps] == ["claim", "overlay", "llm", "sidecar", "publish"]
    overlay = _step(steps, "overlay")
    assert overlay["inputs"] == {"media": {"$step": "claim", "output": "media"}}
    assert "style" not in overlay["config"]
    title = _step(steps, "title")
    assert title["config"]["model"] == "titles-model"
    assert _step(steps, "sidecar")["inputs"]["payload"] == {"$step": "title", "output": "data"}
    assert not (directory / "recipe").exists()
    plan_variants(read_variants(_yaml(_profile_path(tmp_path)), directory))


def test_fixed_title_goes_to_sidecar_fields(cli: ModuleType, tmp_path: Path) -> None:
    """A legacy fixed title becomes the sidecar title field without an LLM step."""
    _write_profile(
        tmp_path,
        data=_legacy_video(
            pipeline=["generation", "assembly"],
            delivery={"title": {"mode": "fixed", "value": "Мой ролик"}},
        ),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    steps = _variants(_profile_path(tmp_path))["main"]["steps"]
    assert "llm" not in [step["cube"] for step in steps]
    sidecar = _step(steps, "sidecar")
    assert sidecar["config"]["fields"] == {
        "type": "video",
        "language": "ru",
        "title": "Мой ролик",
    }
    assert "payload" not in sidecar["inputs"]
    assert _step(steps, "publish")["config"]["origin"] == "generation"


def test_video_without_title_source_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A video profile must keep a source of the non-empty sidecar title."""
    _write_profile(tmp_path, data=_legacy_video(delivery=None))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "title" in report.results[0].errors[0]
    assert not (tmp_path / SUPPLIERS_DIR).exists()


def test_none_title_source_fails(cli: ModuleType, tmp_path: Path) -> None:
    """An explicit none-title profile cannot publish a video."""
    _write_profile(tmp_path, data=_legacy_video(delivery={"title": {"mode": "none"}}))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "title" in report.results[0].errors[0]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"text": None}, "text_prompt"),
        ({"data": _legacy_video(text_model=None)}, "text_model"),
        ({"font": None}, "шрифт"),
    ],
)
def test_text_pipeline_requires_prompt_model_and_font(
    cli: ModuleType, tmp_path: Path, kwargs: dict[str, Any], message: str
) -> None:
    """A text pipeline without its legacy assets is a profile error."""
    _write_profile(tmp_path, **kwargs)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert message in report.results[0].errors[0]
    assert not (tmp_path / SUPPLIERS_DIR).exists()


def test_text_prompt_placeholder_is_rejected(cli: ModuleType, tmp_path: Path) -> None:
    """A prompt with a placeholder cannot be expressed by the llm step."""
    _write_profile(tmp_path, text="Напиши про {topic}.")
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "подстановку" in report.results[0].errors[0]


def test_prompt_template_is_rejected(cli: ModuleType, tmp_path: Path) -> None:
    """A legacy scene template with look substitutions cannot be migrated."""
    directory = _write_profile(tmp_path)
    (directory / "prompt_template.txt").write_text("Сцена: {look}", encoding="utf-8")
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "prompt_template.txt" in report.results[0].errors[0]


def test_shared_font_is_copied(cli: ModuleType, tmp_path: Path) -> None:
    """A shared font is copied into the profile assets and referenced."""
    directory = _write_profile(tmp_path, font="shared")
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    copied = directory / "fonts" / "arialbd.ttf"
    assert copied.read_bytes() == b"font-bytes"
    style = _variants(_profile_path(tmp_path))["main"]["steps"][4]["config"]["style"]
    assert style["font"] == str(copied)


def test_audio_track_becomes_music(cli: ModuleType, tmp_path: Path) -> None:
    """A single legacy track becomes the music input of the overlay."""
    _write_profile(
        tmp_path,
        audio=["loop.mp3"],
        data=_legacy_video(audio=True),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    directory = _profile_path(tmp_path).parent
    steps = _variants(_profile_path(tmp_path))["main"]["steps"]
    overlay = _step(steps, "overlay")
    assert overlay["config"]["audio"] == {"mode": "music"}
    assert overlay["config"]["audio_input"] == "music"
    assert overlay["inputs"]["music"] == "audio/loop.mp3"
    variant = read_variants(_yaml(_profile_path(tmp_path)), directory)[0]
    resolved = next(step for step in variant.steps if step.id == "overlay")
    assert resolved.inputs["music"] == str((directory / "audio" / "loop.mp3").resolve())


def test_several_audio_tracks_become_circular_rotation(cli: ModuleType, tmp_path: Path) -> None:
    """Several legacy tracks become the overlay audio rotation list."""
    _write_profile(
        tmp_path,
        audio=["loop.mp3", "second.wav"],
        data=_legacy_video(audio=True),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    directory = _profile_path(tmp_path).parent
    overlay = _step(_variants(_profile_path(tmp_path))["main"]["steps"], "overlay")
    assert overlay["config"]["audio"] == {"mode": "music"}
    assert overlay["config"]["audio_tracks"] == ["audio/loop.mp3", "audio/second.wav"]
    assert "audio_input" not in overlay["config"]
    assert "music" not in overlay.get("inputs", {})
    variant = read_variants(_yaml(_profile_path(tmp_path)), directory)[0]
    resolved = next(step for step in variant.steps if step.id == "overlay")
    assert resolved.config["audio_tracks"] == [
        str((directory / "audio" / "loop.mp3").resolve()),
        str((directory / "audio" / "second.wav").resolve()),
    ]


def test_custom_audio_dir_is_used(cli: ModuleType, tmp_path: Path) -> None:
    """``audio_dir`` of the legacy profile points at the music folder."""
    _write_profile(
        tmp_path,
        audio=["track.wav"],
        audio_dir="music",
        data=_legacy_video(audio=True, audio_dir="music"),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    overlay = _step(_variants(_profile_path(tmp_path))["main"]["steps"], "overlay")
    assert overlay["inputs"]["music"] == "music/track.wav"


def test_audio_disabled_is_silent(cli: ModuleType, tmp_path: Path) -> None:
    """``audio: false`` keeps the silent legacy final."""
    _write_profile(tmp_path, data=_legacy_video(audio=False))
    assert _run(cli, tmp_path, apply=True).errors == ()
    overlay = _step(_variants(_profile_path(tmp_path))["main"]["steps"], "overlay")
    assert overlay["config"]["audio"] == {"mode": "silent"}
    assert "music" not in overlay["inputs"]


@pytest.mark.parametrize(
    ("audio", "audio_dir", "message"),
    [
        ([], "audio", "mp3/wav"),
        (None, "missing", "не найден"),
    ],
)
def test_unsupported_audio_fails(
    cli: ModuleType,
    tmp_path: Path,
    audio: list[str] | None,
    audio_dir: str,
    message: str,
) -> None:
    """Missing, ambiguous or misplaced legacy music is a profile error."""
    _write_profile(
        tmp_path,
        audio=audio,
        audio_dir=audio_dir,
        data=_legacy_video(audio=True, audio_dir=audio_dir),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert message in report.results[0].errors[0]
    assert not (tmp_path / SUPPLIERS_DIR).exists()


@pytest.mark.parametrize(
    ("audio", "audio_dir", "message"),
    [
        ("loud", None, "bool"),
        ("keep", None, "bool"),
        (True, "../music", "внутри профиля"),
        (True, "/music", "внутри профиля"),
        (True, 7, "строкой"),
    ],
)
def test_unsupported_audio_semantics_fail(
    cli: ModuleType,
    tmp_path: Path,
    audio: Any,
    audio_dir: str | None,
    message: str,
) -> None:
    """A legacy audio setting the overlay cannot express is rejected."""
    overrides: dict[str, Any] = {"audio": audio}
    if audio_dir is not None:
        overrides["audio_dir"] = audio_dir
    _write_profile(tmp_path, data=_legacy_video(**overrides))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert message in report.results[0].errors[0]


def test_symlinked_audio_track_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A symlinked music track is not a regular profile asset."""
    directory = _write_profile(tmp_path, data=_legacy_video(audio=True))
    (directory / "audio").mkdir()
    outside = tmp_path / "track.mp3"
    outside.write_bytes(b"audio-bytes")
    (directory / "audio" / "loop.mp3").symlink_to(outside)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "symlink" in report.results[0].errors[0]


def test_symlinked_audio_dir_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A symlinked music directory escapes the profile assets."""
    directory = _write_profile(tmp_path, data=_legacy_video(audio=True))
    outside = tmp_path / "music"
    outside.mkdir()
    (outside / "loop.mp3").write_bytes(b"audio-bytes")
    (directory / "audio").symlink_to(outside)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "symlink" in report.results[0].errors[0]


def test_intermediate_symlinked_audio_dir_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A symlink above the music folder escapes the profile assets."""
    directory = _write_profile(
        tmp_path,
        data=_legacy_video(audio=True, audio_dir="music/sub"),
    )
    real = directory / "real"
    (real / "sub").mkdir(parents=True)
    (real / "sub" / "loop.mp3").write_bytes(b"audio-bytes")
    (directory / "music").symlink_to(real)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "symlink" in report.results[0].errors[0]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"hug_text": True, "card_width": 0.5}, "взаимоисключающие"),
        ({"text_color": "red"}, "цветом"),
        ({"crop": "stretch"}, "crop"),
    ],
)
def test_unexpressible_style_or_format_fails(
    cli: ModuleType, tmp_path: Path, overrides: dict[str, Any], message: str
) -> None:
    """A legacy style or format outside the overlay contract is an error."""
    _write_profile(tmp_path, data=_legacy_video(**overrides))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert message in report.results[0].errors[0]


def test_existing_supplier_with_other_content_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A different supplier file is never overwritten silently."""
    _write_profile(tmp_path)
    path = _supplier_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("target: 1\nrefill_at: 0\n", encoding="utf-8")
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "уже существует" in report.results[0].errors[0]
    assert _snapshot(tmp_path) == before


def test_existing_prompt_asset_with_other_content_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A hand-written asset with different bytes blocks the migration."""
    directory = _write_profile(tmp_path)
    asset = directory / "recipe" / "text_prompt.txt"
    asset.parent.mkdir(parents=True)
    asset.write_text("другой промпт", encoding="utf-8")
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "уже существует" in report.results[0].errors[0]
    assert asset.read_text(encoding="utf-8") == "другой промпт"
    assert not _supplier_path(tmp_path).exists()


def test_repeat_apply_is_idempotent(cli: ModuleType, tmp_path: Path) -> None:
    """A second apply skips the migrated profile and changes nothing."""
    _write_profile(tmp_path, audio=["loop.mp3"])
    assert _run(cli, tmp_path, apply=True).errors == ()
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    assert report.results[0].status == "skipped"
    assert report.results[0].actions == ()
    assert _snapshot(tmp_path) == before


def test_partial_manual_edit_is_not_overwritten(cli: ModuleType, tmp_path: Path) -> None:
    """A hand-edited migrated profile is reported instead of rewritten."""
    _write_profile(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    payload = _yaml(_profile_path(tmp_path))
    payload["generator"] = {"width": 1080}
    _profile_path(tmp_path).write_text(
        yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8"
    )
    edited = _profile_path(tmp_path).read_bytes()
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "ручная правка" in report.results[0].errors[0]
    assert _profile_path(tmp_path).read_bytes() == edited


def test_failed_profile_does_not_stop_others(cli: ModuleType, tmp_path: Path) -> None:
    """One bad video profile leaves the next one migrated."""
    good = "dating/a_good"
    bad = "dating/b_bad"
    _write_profile(tmp_path, profile_id=good, data=_legacy_video(name="a_good"))
    _write_profile(tmp_path, profile_id=bad, data=_legacy_video(name="b_bad", frames=1))
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    results = {result.profile_id: result for result in report.results}
    assert results[good].errors == ()
    assert results[bad].errors
    assert _supplier_path(tmp_path, "sup-dating-a-good").is_file()
    assert not _supplier_path(tmp_path, "sup-dating-b-bad").exists()


def test_write_failure_rolls_back_and_continues(
    cli: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed profile write restores its files and does not stop the next one."""
    first = "dating/a_first"
    second = "dating/b_second"
    _write_profile(tmp_path, profile_id=first, data=_legacy_video(name="a_first"))
    _write_profile(tmp_path, profile_id=second, data=_legacy_video(name="b_second"))
    first_before = _profile_path(tmp_path, first).read_bytes()
    original = cli._atomic_write_bytes
    state = {"failed": False}

    def flaky(path: Path, payload: bytes) -> None:
        if path.name == "profile.yaml" and not state["failed"]:
            state["failed"] = True
            raise OSError("диск переполнен")
        original(path, payload)

    monkeypatch.setattr(cli, "_atomic_write_bytes", flaky)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    results = {result.profile_id: result for result in report.results}
    assert results[first].errors
    assert results[second].errors == ()
    assert _profile_path(tmp_path, first).read_bytes() == first_before
    assert not _supplier_path(tmp_path, "sup-dating-a-first").exists()
    assert _supplier_path(tmp_path, "sup-dating-b-second").is_file()


def test_symlink_profile_yaml_is_rejected(cli: ModuleType, tmp_path: Path) -> None:
    """A symlinked profile.yaml is reported instead of followed."""
    directory = _write_profile(tmp_path)
    real = directory / "real.yaml"
    (directory / "profile.yaml").rename(real)
    (directory / "profile.yaml").symlink_to(real)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "symlink" in report.results[0].errors[0]
    assert not (tmp_path / SUPPLIERS_DIR).exists()


def test_goal_from_args_and_supplier_id(cli: ModuleType, tmp_path: Path) -> None:
    """Explicit goal arguments reach the supplier and the id stays deterministic."""
    _write_profile(tmp_path, profile_id="dating/Video Profile")
    report = _run(cli, tmp_path, apply=True, target=7, refill_at=1)
    assert report.errors == ()
    assert report.results[0].supplier_id == "sup-dating-video-profile"
    supplier = get_supplier(tmp_path, "sup-dating-video-profile")
    assert supplier.target == 7
    assert supplier.refill_at == 1
