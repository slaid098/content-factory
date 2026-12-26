"""Migration of legacy generation profiles to LTX-style suppliers and recipes."""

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

from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR, SUPPLIERS_DIR
from content_factory.db.connection import connect
from content_factory.db.steps import upsert_settings
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcomeStatus,
)
from content_factory.schemas.steps.settings import StepMode, StepSettings
from content_factory.services.cubes import plan_variants, read_variants
from content_factory.services.cubes.patch import PatchCube
from content_factory.services.suppliers.registry import get_supplier

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "migrate_profiles_to_suppliers.py"
_PROFILE = "dating/gen_1"
_SUPPLIER = "sup-dating-gen-1"
_TEXT = "Сгенерируй текст ролика."
_TEMPLATE = "Portrait of a woman {age_text}, wearing a {dress} dress."
_ROLES = {
    "video_latent": "5",
    "audio_latent": "6",
    "prompt": "8",
    "negative": "9",
    "conditioning": "10",
    "sampler": "11",
    "output": "15",
}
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
_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _load_cli() -> ModuleType:
    """Load ``scripts/migrate_profiles_to_suppliers.py`` as a module."""
    spec = importlib.util.spec_from_file_location(
        "migrate_profiles_to_suppliers_generation", _SCRIPT
    )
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


def _graph() -> dict[str, Any]:
    """Return a minimal legacy LTX-style ComfyUI graph."""
    return {
        "5": {
            "class_type": "EmptyLTXVLatentVideo",
            "inputs": {"width": 704, "height": 1280, "length": 97, "batch_size": 1},
        },
        "6": {
            "class_type": "LTXVEmptyLatentAudio",
            "inputs": {"frames_number": 97, "frame_rate": 25},
        },
        "8": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
        "9": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
        "10": {"class_type": "LTXVConditioning", "inputs": {"frame_rate": 25}},
        "11": {"class_type": "KSampler", "inputs": {"seed": 1}},
        "15": {
            "class_type": "SaveVideo",
            "inputs": {"frame_rate": 25, "filename_prefix": "legacy"},
        },
    }


def _legacy(**overrides: Any) -> dict[str, Any]:
    """Return a complete legacy generation profile."""
    data: dict[str, Any] = {
        "name": "gen_1",
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "text", "assembly"],
        "production": [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}],
        "count": 3,
        "width": 704,
        "height": 1280,
        "frames": 97,
        "fps": 25,
        "image": "runpod/ltx:latest",
        "gpu": "L40S",
        "max_cost": 1.5,
        "language": "ru",
        "niche": "dating",
        "font": "arialbd.ttf",
        "text_model": "profile-text-model",
        "size": 0.06,
        "block1_y": 0.62,
        "gap": 0.05,
        "text_color": "#3B2A20",
        "text_bg_color": "#FFF1DC",
        "delivery": {"title": {"mode": "fixed", "value": "Мой ролик"}},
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
    workflow: Mapping[str, Any] | None = None,
    roles: Mapping[str, Any] | None = _ROLES,
    shared_workflow: bool = False,
    looks: Any = None,
    overrides: Mapping[str, Any] | None = None,
    template: str | None = _TEMPLATE,
    prompts: str | None = None,
    text_prompt: str | None = None,
    font: str | None = "local",
    audio: Sequence[str] | None = ("track.mp3",),
    audio_dir: str = "audio",
) -> Path:
    """Create a legacy generation profile directory with its assets."""
    category, name = profile_id.split("/", 1)
    directory = data_dir / PROFILES_DIR / category / name
    (directory / "fonts").mkdir(parents=True, exist_ok=True)
    payload = _legacy() if data is None else data
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8"
    )
    graph = _graph() if workflow is None else workflow
    if shared_workflow:
        shared = data_dir / PROFILES_DIR / "_shared" / "workflows"
        shared.mkdir(parents=True, exist_ok=True)
        (shared / "video_gen_workflow.json").write_text(
            json.dumps({"roles": dict(_ROLES), "graph": graph}, ensure_ascii=False),
            encoding="utf-8",
        )
    else:
        (directory / "workflow.json").write_text(
            json.dumps(graph, ensure_ascii=False), encoding="utf-8"
        )
    if roles is not None:
        (directory / "workflow_roles.json").write_text(
            json.dumps(dict(roles), ensure_ascii=False), encoding="utf-8"
        )
    if looks is not None:
        (directory / "looks.yaml").write_text(
            yaml.safe_dump(looks, allow_unicode=True), encoding="utf-8"
        )
    if overrides is not None:
        (directory / "look_overrides.yaml").write_text(
            yaml.safe_dump(overrides, allow_unicode=True), encoding="utf-8"
        )
    if template is not None:
        (directory / "prompt_template.txt").write_text(template, encoding="utf-8")
    if prompts is not None:
        (directory / "prompts.yaml").write_text(prompts, encoding="utf-8")
    if text_prompt is not None:
        (directory / "text_prompt.txt").write_text(text_prompt, encoding="utf-8")
    if font == "local":
        (directory / "fonts" / "arialbd.ttf").write_bytes(b"font-bytes")
    elif font == "shared":
        shared_fonts = data_dir / PROFILES_DIR / "_shared" / "fonts"
        shared_fonts.mkdir(parents=True, exist_ok=True)
        (shared_fonts / "arialbd.ttf").write_bytes(b"font-bytes")
    if audio is not None:
        folder = directory / audio_dir
        folder.mkdir(parents=True, exist_ok=True)
        for track in audio:
            (folder / track).write_bytes(b"audio-bytes")
    return directory


def _prompts() -> str:
    """Return a prompt library with one text card."""
    return yaml.safe_dump({"text": [{"id": "main", "body": _TEXT}]}, allow_unicode=True)


def _looks(*ids: str) -> dict[str, Any]:
    """Return look cards with a dress value per id."""
    return {"looks": [{"id": look, "age": 25, "dress": f"{look}-dress"} for look in ids]}


def _yaml(path: Path) -> dict[str, Any]:
    """Read a YAML file as a mapping."""
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _json(path: Path) -> dict[str, Any]:
    """Read a JSON file as a mapping."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _snapshot(root: Path) -> dict[str, bytes]:
    """Return every durable file of *root* with its bytes."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.name.endswith(("-shm", "-wal"))
    }


def _profile_path(data_dir: Path, profile_id: str = _PROFILE) -> Path:
    """Return the profile file path of one id."""
    category, name = profile_id.split("/", 1)
    return data_dir / PROFILES_DIR / category / name / "profile.yaml"


def _supplier_directory(data_dir: Path, supplier_id: str = _SUPPLIER) -> Path:
    """Return the supplier directory of one id."""
    return data_dir / SUPPLIERS_DIR / supplier_id


def _supplier_path(data_dir: Path, supplier_id: str = _SUPPLIER) -> Path:
    """Return the supplier file path of one id."""
    return _supplier_directory(data_dir, supplier_id) / "supplier.yaml"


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


def _patch(
    document: Mapping[str, Any],
    config: Mapping[str, Any],
    data_dir: Path,
    key: str = "item-1",
) -> dict[str, Any]:
    """Apply one loaded patch config to the supplier document."""
    result = PatchCube().run(
        [CubeItem(key=key, inputs={"document": document})],
        config,
        context=CubeContext(data_dir=data_dir, work_dir=data_dir),
    )
    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    patched = outcome.outputs["document"]
    assert isinstance(patched, dict)
    return patched


def _init_db(data_dir: Path) -> None:
    """Create the operational database with all migrations."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    connection.close()


def _store_step_settings(data_dir: Path, profile_id: str = _PROFILE) -> None:
    """Store a generation step goal that overrides the config defaults."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        upsert_settings(
            connection,
            StepSettings(
                profile_id=profile_id,
                step="generation",
                mode=StepMode.AUTO,
                target=7,
                refill_at=1,
                limit=5,
                max_errors=3,
                max_idle_ticks=4,
            ),
            _NOW.isoformat(),
        )
        connection.commit()
    finally:
        connection.close()


def test_dry_run_plans_and_writes_nothing(cli: ModuleType, tmp_path: Path) -> None:
    """A dry-run reports the plan and changes neither files nor the database."""
    _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    _init_db(tmp_path)
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path)
    assert report.errors == ()
    assert report.exit_code == 0
    result = report.results[0]
    assert result.status == "planned"
    assert result.method == "generation"
    assert result.supplier_id == _SUPPLIER
    assert {action.kind for action in result.actions} == {"supplier", "asset", "profile"}
    assert _snapshot(tmp_path) == before
    assert not _supplier_directory(tmp_path).exists()


def test_apply_writes_ltx_supplier(cli: ModuleType, tmp_path: Path) -> None:
    """Apply creates the server/patch/comfy/download/stash supplier."""
    directory = _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    assert supplier.target == 20
    assert supplier.refill_at == 2
    assert list(supplier.variants) == ["main"]
    steps = supplier.variants["main"].steps
    assert [step.cube for step in steps] == ["server", "patch", "comfy", "download", "stash"]
    assert steps[0].config == {
        "profile": {
            "name": _PROFILE,
            "gpu": "L40S",
            "image": "runpod/ltx:latest",
            "max_cost": 1.5,
        }
    }
    assert steps[1].inputs["document"]["roles"] == _ROLES
    assert steps[1].inputs["document"]["graph"] == _graph()
    assert steps[1].config["unpack"] == "graph"
    assert steps[2].config == {"stages": [{"graph_input": "graph", "outputs": {"video": "15"}}]}
    assert steps[2].inputs["server"] == {"$step": "server", "output": "server"}
    assert steps[2].inputs["graph"] == {"$step": "patch", "output": "document"}
    assert steps[3].config == {"outputs": {"video": "dating-gen-1_main.mp4"}}
    assert steps[4].inputs["media"] == "dating-gen-1_main.mp4"
    assert steps[4].config == {"supplier_id": _SUPPLIER, "type": "video"}
    raw = _yaml(_supplier_path(tmp_path))
    patch = raw["recipe"]["variants"]["main"]["steps"][1]
    assert patch["inputs"]["document"] == {"$file": "workflow.json"}
    patched = _patch(steps[1].inputs["document"], steps[1].config, tmp_path)
    assert patched["5"]["inputs"] == {"width": 704, "height": 1280, "length": 97, "batch_size": 1}
    assert patched["6"]["inputs"] == {"frames_number": 97, "frame_rate": 25}
    assert patched["8"]["inputs"]["text"] == (
        "Portrait of a woman in her late twenties, wearing a default-dress dress."
    )
    assert patched["11"]["inputs"]["seed"] != 1
    assert patched["15"]["inputs"] == {
        "frame_rate": 25,
        "filename_prefix": "dating-gen-1_main",
        "save_metadata": False,
    }
    assert directory.is_dir()


def test_apply_writes_generation_recipe(cli: ModuleType, tmp_path: Path) -> None:
    """Apply creates a claim-first recipe with overlay, sidecar and publish."""
    directory = _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    assert _run(cli, tmp_path, apply=True).errors == ()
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
        "sidecar",
        "publish",
    ]
    assert all(step["cube"] not in _FORBIDDEN_CUBES for step in steps)
    assert steps[0]["config"] == {"supplier": _SUPPLIER, "variant": "main"}
    assert steps[1]["config"]["model"] == "profile-text-model"
    assert steps[1]["config"]["system"] == _TEXT
    assert steps[5]["config"]["fields"] == {
        "type": "video",
        "language": "ru",
        "title": "Мой ролик",
    }
    overlay = steps[4]
    assert overlay["config"]["output"] == "dating-gen-1_main.mp4"
    assert "format" not in overlay["config"]
    assert overlay["config"]["audio"] == {"mode": "music"}
    assert overlay["config"]["audio_input"] == "music"
    assert overlay["config"]["style"]["text_bg_color"] == "#FFF1DC"
    assert overlay["config"]["style"]["font"] == str(directory / "fonts" / "arialbd.ttf")
    assert overlay["inputs"]["media"] == {"$step": "claim", "output": "media"}
    assert overlay["inputs"]["block1"] == {"$step": "text_block1", "output": "prompt"}
    assert overlay["inputs"]["block2"] == {"$step": "text_block2", "output": "prompt"}
    assert overlay["inputs"]["music"] == "audio/track.mp3"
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
    for key in ("production", "generator", "engine_profile", "content_id", "checks", "jade"):
        assert key not in payload
    assert payload["profile_type"] == "shorts"
    assert payload["method"] == "generation"
    assert payload["theme"] == "dating"


def test_workflow_asset_is_copied_and_sources_kept(cli: ModuleType, tmp_path: Path) -> None:
    """The supplier gets a regular workflow asset and legacy files stay."""
    directory = _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    before = {
        name: (directory / name).read_bytes()
        for name in ("workflow.json", "workflow_roles.json", "looks.yaml", "prompt_template.txt")
    }
    assert _run(cli, tmp_path, apply=True).errors == ()
    asset = _supplier_directory(tmp_path) / "workflow.json"
    assert asset.is_file()
    assert not asset.is_symlink()
    assert _json(asset) == {"roles": _ROLES, "graph": _graph()}
    for name, payload in before.items():
        assert (directory / name).read_bytes() == payload
    assert (directory / "audio" / "track.mp3").is_file()


def test_shared_workflow_is_used_and_copied(cli: ModuleType, tmp_path: Path) -> None:
    """A profile without workflow.json falls back to the shared graph."""
    _write_profile(
        tmp_path,
        looks=_looks("default"),
        prompts=_prompts(),
        shared_workflow=True,
        roles=None,
    )
    assert _run(cli, tmp_path, apply=True).errors == ()
    asset = _json(_supplier_directory(tmp_path) / "workflow.json")
    assert asset == {"roles": _ROLES, "graph": _graph()}
    assert _supplier_path(tmp_path).is_file()


def test_embedded_roles_are_used(cli: ModuleType, tmp_path: Path) -> None:
    """Roles embedded in workflow.json replace the companion file."""
    _write_profile(
        tmp_path,
        looks=_looks("default"),
        prompts=_prompts(),
        workflow={"roles": dict(_ROLES), "graph": _graph()},
        roles=None,
    )
    assert _run(cli, tmp_path, apply=True).errors == ()
    assert _json(_supplier_directory(tmp_path) / "workflow.json") == {
        "roles": _ROLES,
        "graph": _graph(),
    }


def test_negative_prompt_and_cfg_are_patched(cli: ModuleType, tmp_path: Path) -> None:
    """The legacy negative prompt and sampler cfg reach the graph."""
    directory = _write_profile(
        tmp_path,
        data=_legacy(cfg=3.0),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    (directory / "negative_prompt.txt").write_text("размытие, текст", encoding="utf-8")
    assert _run(cli, tmp_path, apply=True).errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    patch_step = _step_of(supplier.variants["main"], "patch")
    patched = _patch(patch_step.inputs["document"], patch_step.config, tmp_path)
    assert patched["9"]["inputs"]["text"] == "размытие, текст"
    assert patched["11"]["inputs"]["cfg"] == 3.0


def test_multiple_looks_create_variants(cli: ModuleType, tmp_path: Path) -> None:
    """Several looks become separate supplier and profile variants."""
    _write_profile(tmp_path, looks=_looks("day", "night"), prompts=_prompts())
    assert _run(cli, tmp_path, apply=True).errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    assert list(supplier.variants) == ["day", "night"]
    prompts = []
    for variant in supplier.variants.values():
        patch_step = _step_of(variant, "patch")
        patched = _patch(patch_step.inputs["document"], patch_step.config, tmp_path)
        prompts.append(patched["8"]["inputs"]["text"])
    assert prompts == [
        "Portrait of a woman in her late twenties, wearing a day-dress dress.",
        "Portrait of a woman in her late twenties, wearing a night-dress dress.",
    ]
    variants = _variants(_profile_path(tmp_path))
    assert list(variants) == ["day", "night"]
    assert variants["night"]["steps"][0]["config"] == {
        "supplier": _SUPPLIER,
        "variant": "night",
    }
    assert variants["night"]["steps"][4]["config"]["output"] == "dating-gen-1_night.mp4"


def test_look_override_is_used(cli: ModuleType, tmp_path: Path) -> None:
    """A stored look override becomes the fixed scene prompt."""
    _write_profile(
        tmp_path,
        looks=_looks("default"),
        prompts=_prompts(),
        overrides={"prompts": {"default": "Кастомная сцена без шаблона."}},
    )
    assert _run(cli, tmp_path, apply=True).errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    patch_step = _step_of(supplier.variants["main"], "patch")
    patched = _patch(patch_step.inputs["document"], patch_step.config, tmp_path)
    assert patched["8"]["inputs"]["text"] == "Кастомная сцена без шаблона."


def test_generated_title_adds_title_step(cli: ModuleType, tmp_path: Path) -> None:
    """A generated delivery title keeps the llm title step before sidecar."""
    _write_profile(
        tmp_path,
        data=_legacy(
            delivery={
                "title": {
                    "mode": "generated",
                    "model": "titles-model",
                    "rules": "- Назови ролик коротко.",
                }
            }
        ),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    assert _run(cli, tmp_path, apply=True).errors == ()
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
    assert steps[5]["config"]["model"] == "titles-model"
    assert steps[5]["config"]["system"] == "- Назови ролик коротко."


def test_audio_false_is_a_silent_final(cli: ModuleType, tmp_path: Path) -> None:
    """Legacy audio-off strips the generated audio like the overlay does."""
    _write_profile(tmp_path, data=_legacy(audio=False), looks=_looks("default"), prompts=_prompts())
    assert _run(cli, tmp_path, apply=True).errors == ()
    overlay = _step(_variants(_profile_path(tmp_path))["main"]["steps"], "overlay")
    assert overlay["config"]["audio"] == {"mode": "silent"}
    assert "audio_input" not in overlay["config"]
    assert "music" not in overlay["inputs"]


def test_custom_audio_dir_is_used(cli: ModuleType, tmp_path: Path) -> None:
    """A custom audio_dir is resolved relative to the profile."""
    _write_profile(
        tmp_path,
        data=_legacy(audio_dir="music"),
        looks=_looks("default"),
        prompts=_prompts(),
        audio_dir="music",
    )
    assert _run(cli, tmp_path, apply=True).errors == ()
    overlay = _step(_variants(_profile_path(tmp_path))["main"]["steps"], "overlay")
    assert overlay["inputs"]["music"] == "music/track.mp3"


def test_multiple_audio_tracks_become_circular_rotation(cli: ModuleType, tmp_path: Path) -> None:
    """Rotating several legacy tracks becomes the overlay audio rotation."""
    _write_profile(
        tmp_path,
        looks=_looks("default"),
        prompts=_prompts(),
        audio=("a.mp3", "b.wav"),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    overlay = _step(_variants(_profile_path(tmp_path))["main"]["steps"], "overlay")
    assert overlay["config"]["audio_tracks"] == ["audio/a.mp3", "audio/b.wav"]
    assert overlay["config"]["audio"] == {"mode": "music"}
    assert "audio_input" not in overlay["config"]
    assert "music" not in overlay["inputs"]


def test_posts_generation_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A posts generation profile is rejected explicitly."""
    _write_profile(
        tmp_path,
        data=_legacy(profile_type="posts"),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "posts/generation не поддержано" in report.results[0].errors[0]
    assert not _supplier_directory(tmp_path).exists()


def test_bad_production_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A non-vast producer or a photo type is rejected."""
    _write_profile(
        tmp_path,
        data=_legacy(production=[{"producer": "card", "type": "photo", "qa": ["image"]}]),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "producer должен быть vast" in report.results[0].errors[0]


def test_missing_production_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A generation profile without production is rejected."""
    _write_profile(
        tmp_path,
        data=_legacy(production=None),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "нет production" in report.results[0].errors[0]


def test_missing_required_generator_fields_fail(cli: ModuleType, tmp_path: Path) -> None:
    """Every mandatory legacy generator field is required."""
    _write_profile(
        tmp_path,
        data=_legacy(max_cost=None, image=None),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    error = report.results[0].errors[0]
    assert "max_cost" in error
    assert "image" in error


def test_generator_block_is_accepted(cli: ModuleType, tmp_path: Path) -> None:
    """Mandatory fields may live in the legacy generator block."""
    data = _legacy()
    block = {key: data.pop(key) for key in ("count", "width", "height", "frames", "fps")}
    data["image"] = "runpod/ltx:latest"
    data["gpu"] = "L40S"
    data["max_cost"] = 1.5
    data["generator"] = block
    _write_profile(tmp_path, data=data, looks=_looks("default"), prompts=_prompts())
    assert _run(cli, tmp_path, apply=True).errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    patch_step = _step_of(supplier.variants["main"], "patch")
    patched = _patch(patch_step.inputs["document"], patch_step.config, tmp_path)
    assert patched["5"]["inputs"]["width"] == 704
    assert patched["5"]["inputs"]["length"] == 97


def test_rent_options_are_migrated(cli: ModuleType, tmp_path: Path) -> None:
    """Legacy rental filters and the rent block reach the server cube."""
    data = _legacy()
    data["disk_space"] = 120
    data["generator"] = {"rent": {"gpu_ram": 48}}
    _write_profile(tmp_path, data=data, looks=_looks("default"), prompts=_prompts())
    assert _run(cli, tmp_path, apply=True).errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    server = _step_of(supplier.variants["main"], "server")
    assert server.config["profile"]["rent"] == {"gpu_ram": 48, "disk_space": 120}


def test_conflicting_rent_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A rent block that disagrees with the root field is rejected."""
    data = _legacy(disk_space=120)
    data["generator"] = {"rent": {"disk_space": 80}}
    _write_profile(tmp_path, data=data, looks=_looks("default"), prompts=_prompts())
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "расходится" in report.results[0].errors[0]


def test_frames_jitter_fails(cli: ModuleType, tmp_path: Path) -> None:
    """Variable frame counts are not expressible by the fixed graph patch."""
    _write_profile(
        tmp_path,
        data=_legacy(frames_jitter=3),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "frames_jitter" in report.results[0].errors[0]


def test_missing_workflow_fails(cli: ModuleType, tmp_path: Path) -> None:
    """Neither a profile workflow nor a shared graph gives an explicit error."""
    directory = _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    (directory / "workflow.json").unlink()
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "workflow.json" in report.results[0].errors[0]


def test_missing_roles_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A plain graph without a role map cannot be patched."""
    _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts(), roles=None)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "нет ролей workflow" in report.results[0].errors[0]


def test_missing_roles_file_with_wrapper_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A role map that lacks mandatory roles is rejected."""
    _write_profile(
        tmp_path,
        looks=_looks("default"),
        prompts=_prompts(),
        roles={"video_latent": "5"},
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "обязательных ролей" in report.results[0].errors[0]


def test_broken_workflow_json_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A broken workflow JSON is reported instead of crashing."""
    directory = _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    (directory / "workflow.json").write_text("{", encoding="utf-8")
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "битый JSON" in report.results[0].errors[0]


def test_missing_looks_fails(cli: ModuleType, tmp_path: Path) -> None:
    """Generation requires appearance cards."""
    _write_profile(tmp_path, looks=None, prompts=_prompts())
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "нет looks.yaml" in report.results[0].errors[0]


def test_missing_template_fails(cli: ModuleType, tmp_path: Path) -> None:
    """Generation requires a scene template."""
    _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts(), template=None)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "prompt_template.txt" in report.results[0].errors[0]


def test_missing_prompts_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A text pipeline without any text prompt source is rejected."""
    _write_profile(tmp_path, looks=_looks("default"), prompts=None)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "text_prompt.txt" in report.results[0].errors[0]


def test_text_without_model_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A text pipeline without text_model is rejected."""
    _write_profile(
        tmp_path,
        data=_legacy(text_model=None),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "text_model" in report.results[0].errors[0]


def test_video_without_title_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A video without a non-empty title source is rejected."""
    _write_profile(
        tmp_path,
        data=_legacy(delivery=None),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "title" in report.results[0].errors[0]


def test_unfilled_placeholder_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A template placeholder without a look value is rejected."""
    _write_profile(
        tmp_path,
        looks={"looks": [{"id": "default", "age": 25}]},
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "dress" in report.results[0].errors[0]


def test_spin_options_fail(cli: ModuleType, tmp_path: Path) -> None:
    """Random spin alternatives have no fixed patch equivalent."""
    _write_profile(
        tmp_path,
        looks=_looks("default"),
        prompts=_prompts(),
        template="Portrait of a {red|blue} dress.",
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "спин-вариант" in report.results[0].errors[0]


def test_unexpressible_style_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A style value outside the overlay card contract is rejected."""
    _write_profile(
        tmp_path,
        data=_legacy(text_bg_color="red"),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "text_bg_color" in report.results[0].errors[0]


def test_hug_text_with_card_width_fails(cli: ModuleType, tmp_path: Path) -> None:
    """The mutually exclusive legacy card modes are rejected."""
    _write_profile(
        tmp_path,
        data=_legacy(hug_text=True, card_width=0.5),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "взаимоисключающие" in report.results[0].errors[0]


def test_jade_and_checks_fail(cli: ModuleType, tmp_path: Path) -> None:
    """Legacy text checks are not silently dropped."""
    _write_profile(
        tmp_path,
        data=_legacy(jade=True),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "jade" in report.results[0].errors[0]


def test_symlinked_workflow_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A symlinked workflow.json is rejected."""
    directory = _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    real = directory / "real_workflow.json"
    (directory / "workflow.json").rename(real)
    (directory / "workflow.json").symlink_to(real)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "symlink" in report.results[0].errors[0]


def test_symlinked_roles_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A symlinked workflow_roles.json is rejected."""
    directory = _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    real = directory / "real_roles.json"
    (directory / "workflow_roles.json").rename(real)
    (directory / "workflow_roles.json").symlink_to(real)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "symlink" in report.results[0].errors[0]


def test_existing_supplier_with_other_content_fails(cli: ModuleType, tmp_path: Path) -> None:
    """An existing supplier with different content is never overwritten."""
    _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    supplier_dir = _supplier_directory(tmp_path)
    supplier_dir.mkdir(parents=True)
    (supplier_dir / "supplier.yaml").write_text("target: 1\n", encoding="utf-8")
    before = _profile_path(tmp_path).read_bytes()
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "не перезаписывается" in report.results[0].errors[0]
    assert (supplier_dir / "supplier.yaml").read_text(encoding="utf-8") == "target: 1\n"
    assert _profile_path(tmp_path).read_bytes() == before


def test_existing_workflow_asset_of_other_content_fails(cli: ModuleType, tmp_path: Path) -> None:
    """An existing supplier workflow asset is not silently replaced."""
    _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    supplier_dir = _supplier_directory(tmp_path)
    supplier_dir.mkdir(parents=True)
    (supplier_dir / "workflow.json").write_text("{}\n", encoding="utf-8")
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "не перезаписывается" in report.results[0].errors[0]
    assert (supplier_dir / "workflow.json").read_text(encoding="utf-8") == "{}\n"


def test_repeat_apply_is_idempotent(cli: ModuleType, tmp_path: Path) -> None:
    """A second apply skips the migrated profile and changes nothing."""
    _write_profile(tmp_path, looks=_looks("day", "night"), prompts=_prompts())
    assert _run(cli, tmp_path, apply=True).errors == ()
    before = _snapshot(tmp_path)
    report = _run(cli, tmp_path, apply=True)
    assert report.errors == ()
    assert report.results[0].status == "skipped"
    assert report.results[0].actions == ()
    assert _snapshot(tmp_path) == before


def test_partial_manual_edit_is_not_overwritten(cli: ModuleType, tmp_path: Path) -> None:
    """A hand-edited migrated profile is reported instead of rewritten."""
    _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    assert _run(cli, tmp_path, apply=True).errors == ()
    payload = _yaml(_profile_path(tmp_path))
    payload["generator"] = {"width": 704}
    _profile_path(tmp_path).write_text(
        yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8"
    )
    edited = _profile_path(tmp_path).read_bytes()
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "ручная правка" in report.results[0].errors[0]
    assert _profile_path(tmp_path).read_bytes() == edited


def test_failed_profile_does_not_stop_others(cli: ModuleType, tmp_path: Path) -> None:
    """One bad generation profile leaves the next one migrated."""
    good = "dating/a_good"
    bad = "dating/b_bad"
    _write_profile(
        tmp_path,
        profile_id=good,
        data=_legacy(name="a_good"),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    _write_profile(
        tmp_path,
        profile_id=bad,
        data=_legacy(name="b_bad", frames=1),
        looks=_looks("default"),
        prompts=_prompts(),
    )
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
    """A failed workflow write restores the supplier and does not stop the next one."""
    first = "dating/a_first"
    second = "dating/b_second"
    _write_profile(
        tmp_path,
        profile_id=first,
        data=_legacy(name="a_first"),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    _write_profile(
        tmp_path,
        profile_id=second,
        data=_legacy(name="b_second"),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    first_before = _profile_path(tmp_path, first).read_bytes()
    original = cli._atomic_write_bytes
    state = {"failed": False}

    def flaky(path: Path, payload: bytes) -> None:
        if path.name == "workflow.json" and not state["failed"]:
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


def test_goal_from_config_and_database(cli: ModuleType, tmp_path: Path) -> None:
    """Config defaults are overridden by the stored generation step goal."""
    _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        yaml.safe_dump({"generator": {"target": 5, "refill_at": 1}}), encoding="utf-8"
    )
    _init_db(tmp_path)
    before = _snapshot(tmp_path)
    dry = _run(cli, tmp_path)
    assert dry.errors == ()
    assert dry.results[0].status == "planned"
    assert _snapshot(tmp_path) == before
    _store_step_settings(tmp_path)
    assert _run(cli, tmp_path, apply=True).errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    assert supplier.target == 7
    assert supplier.refill_at == 1


def test_config_goal_is_used_without_database(cli: ModuleType, tmp_path: Path) -> None:
    """The config generator section feeds the supplier goal."""
    _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        yaml.safe_dump({"generator": {"target": 5, "refill_at": 1}}), encoding="utf-8"
    )
    assert _run(cli, tmp_path, apply=True).errors == ()
    supplier = get_supplier(tmp_path, _SUPPLIER)
    assert supplier.target == 5
    assert supplier.refill_at == 1


def test_invalid_goal_is_reported(cli: ModuleType, tmp_path: Path) -> None:
    """An impossible refill threshold fails every selected profile."""
    _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    report = _run(cli, tmp_path, target=2, refill_at=2)
    assert report.exit_code == 1
    assert "--refill-at" in report.results[0].errors[0]


def test_photo_type_with_vast_producer_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A vast producer with a photo type cannot become a video supplier."""
    _write_profile(
        tmp_path,
        data=_legacy(production=[{"producer": "vast", "type": "photo"}]),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "несовместим с type" in report.results[0].errors[0]


def test_invalid_count_fails(cli: ModuleType, tmp_path: Path) -> None:
    """The legacy count must be a positive integer."""
    _write_profile(
        tmp_path,
        data=_legacy(count=0),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "count" in report.results[0].errors[0]


def test_missing_font_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A text pipeline without the required overlay font is rejected."""
    _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts(), font=None)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "шрифт" in report.results[0].errors[0]


def test_non_bool_audio_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A legacy audio value outside bool cannot become an overlay mode."""
    _write_profile(
        tmp_path,
        data=_legacy(audio="loop"),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "должен быть bool" in report.results[0].errors[0]


def test_symlinked_template_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A symlinked scene template is rejected."""
    directory = _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    real = directory / "real_template.txt"
    (directory / "prompt_template.txt").rename(real)
    (directory / "prompt_template.txt").symlink_to(real)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "symlink" in report.results[0].errors[0]


def test_symlinked_audio_track_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A symlinked music track is rejected."""
    directory = _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    real = directory / "real_track.mp3"
    (directory / "audio" / "track.mp3").rename(real)
    (directory / "audio" / "track.mp3").symlink_to(real)
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "symlink" in report.results[0].errors[0]


def test_unsafe_look_id_fails(cli: ModuleType, tmp_path: Path) -> None:
    """A look id without a safe slug cannot become a supplier variant."""
    _write_profile(tmp_path, looks=_looks("!!!"), prompts=_prompts())
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "безопасного id" in report.results[0].errors[0]


def test_existing_text_prompt_asset_is_not_overwritten(cli: ModuleType, tmp_path: Path) -> None:
    """A copied text prompt asset with other content blocks the migration."""
    directory = _write_profile(tmp_path, looks=_looks("default"), prompts=_prompts())
    recipe_dir = directory / "recipe"
    recipe_dir.mkdir()
    (recipe_dir / "text_prompt.txt").write_text("чужая ручная правка", encoding="utf-8")
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "не перезаписывается" in report.results[0].errors[0]
    assert (recipe_dir / "text_prompt.txt").read_text(encoding="utf-8") == "чужая ручная правка"


def test_checks_fail(cli: ModuleType, tmp_path: Path) -> None:
    """Legacy text checks are not silently dropped."""
    _write_profile(
        tmp_path,
        data=_legacy(checks=["jade"]),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "checks" in report.results[0].errors[0]


def test_video_without_text_pipeline_draws_no_card(cli: ModuleType, tmp_path: Path) -> None:
    """A generation video without text keeps music but draws no text card."""
    directory = _write_profile(
        tmp_path,
        data=_legacy(pipeline=["generation", "assembly"]),
        looks=_looks("default"),
    )
    assert _run(cli, tmp_path, apply=True).errors == ()
    steps = _variants(_profile_path(tmp_path))["main"]["steps"]
    assert [step["cube"] for step in steps] == ["claim", "overlay", "sidecar", "publish"]
    overlay = _step(steps, "overlay")
    assert "style" not in overlay["config"]
    assert overlay["config"]["audio"] == {"mode": "music"}
    assert overlay["config"]["audio_input"] == "music"
    assert overlay["inputs"] == {
        "media": {"$step": "claim", "output": "media"},
        "music": "audio/track.mp3",
    }
    plan_variants(read_variants(_yaml(_profile_path(tmp_path)), directory))


def test_zero_disk_space_fails(cli: ModuleType, tmp_path: Path) -> None:
    """The server cube requires disk_space >= 1, so migration rejects zero."""
    _write_profile(
        tmp_path,
        data=_legacy(disk_space=0),
        looks=_looks("default"),
        prompts=_prompts(),
    )
    report = _run(cli, tmp_path, apply=True)
    assert report.exit_code == 1
    assert "disk_space" in report.results[0].errors[0]
    assert ">= 1" in report.results[0].errors[0]
    assert not _supplier_directory(tmp_path).exists()
