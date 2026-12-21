"""LTX silent/voice recipe variants: templates, roles, dry-run plan, audio."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from content_factory.exceptions.generator import ProfileError
from content_factory.services.cubes.recipe import plan_variants, read_variants
from content_factory.services.generator.workflow_roles import validate_roles

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ltx"
SECRET_RE = re.compile(r"(token|secret|api[_-]?key|password|bearer)", re.IGNORECASE)


def _data() -> dict[str, Any]:
    return yaml.safe_load((FIXTURE / "profile.yaml").read_text(encoding="utf-8"))


def test_ltx_variants_resolve_templates_by_file_marker() -> None:
    data = _data()
    variants = {variant.id: variant for variant in read_variants(data, FIXTURE)}
    assert set(variants) == {"silent", "voice"}

    silent = {step.id: step for step in variants["silent"].steps}
    assert silent["download"].inputs["audio"] is False
    assert [step.cube for step in variants["silent"].steps] == [
        "server",
        "comfy",
        "download",
        "check",
        "sidecar",
        "publish",
    ]
    silent_template = silent["comfy"].inputs["graph"]
    assert isinstance(silent_template, dict)
    assert validate_roles(silent_template["roles"])["sampler"]

    voice = {step.id: step for step in variants["voice"].steps}
    assert voice["download"].inputs["audio"] is True
    assert voice["download"].inputs["audio_dir"] == "audio"
    voice_template = voice["comfy"].inputs["graph"]
    assert validate_roles(voice_template["roles"])["audio_latent"]


def test_ltx_variants_dry_run_plan_reports_steps_cubes_and_work_type() -> None:
    variants = read_variants(_data(), FIXTURE)
    plans = plan_variants(variants)
    assert {plan.variant_id for plan in plans} == {"silent", "voice"}
    for plan in plans:
        assert plan.type.value == "video"
        assert [step.cube for step in plan.steps] == [
            "server",
            "comfy",
            "download",
            "check",
            "sidecar",
            "publish",
        ]
        assert all(step.work_type for step in plan.steps)


@pytest.mark.parametrize("name", ["ltx_silent.json", "ltx_voice.json"])
def test_ltx_fixture_templates_have_roles_and_no_secrets(name: str) -> None:
    raw = (FIXTURE / name).read_text(encoding="utf-8")
    assert SECRET_RE.search(raw) is None
    template = json.loads(raw)
    roles = validate_roles(template["roles"])
    assert roles["video_latent"] in template["graph"]
    assert roles["audio_latent"] in template["graph"]


def test_ltx_voice_without_audio_track_is_profile_error(tmp_path: Path) -> None:
    from content_factory.services.generator.postprocess import _choose_audio
    from content_factory.services.generator.profiles import load_profile

    root = tmp_path / "profiles"
    directory = root / "dating" / "ltx_voice"
    directory.mkdir(parents=True)
    (directory / "workflow.json").write_text(
        (FIXTURE / "ltx_voice.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (directory / "prompt_template.txt").write_text("сцена", encoding="utf-8")
    (directory / "looks.yaml").write_text(yaml.safe_dump({"looks": []}), encoding="utf-8")
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(
            {
                "profile_type": "shorts",
                "method": "generation",
                "pipeline": ["generation", "assembly"],
                "production": [{"producer": "vast", "type": "video"}],
                "audio": True,
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ProfileError):
        load_profile("dating/ltx_voice", root)
    assert _choose_audio is not None
