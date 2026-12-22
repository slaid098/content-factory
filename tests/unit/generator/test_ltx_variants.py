"""LTX silent/voice recipe variants: templates, roles, dry-run plan, audio."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.unit.generator.helpers import make_profile

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.cubes.contract import CubeContext, CubeItem
from content_factory.services.cubes import (
    check,
    comfy_config,
    download,
    llm,
    overlay,
    patch,
    publish,
    server,
    sidecar,
)
from content_factory.services.cubes.recipe import plan_variants, read_variants
from content_factory.services.generator.profiles import load_profile
from content_factory.services.generator.workflow_roles import validate_roles

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ltx"
SECRET_RE = re.compile(r"(token|secret|api[_-]?key|password|bearer)", re.IGNORECASE)
SILENT_CUBES = ["server", "patch", "comfy", "download", "check", "llm", "sidecar", "publish"]
VOICE_CUBES = [
    "server",
    "patch",
    "comfy",
    "download",
    "overlay",
    "check",
    "llm",
    "sidecar",
    "publish",
]


def _data() -> dict[str, Any]:
    return yaml.safe_load((FIXTURE / "profile.yaml").read_text(encoding="utf-8"))


def _copy_profile(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "profiles"
    target = root / "dating" / "ltx"
    target.parent.mkdir(parents=True)
    shutil.copytree(FIXTURE, target)
    return root, target


def test_ltx_variants_resolve_templates_by_file_marker() -> None:
    variants = {variant.id: variant for variant in read_variants(_data(), FIXTURE)}
    assert set(variants) == {"silent", "voice"}

    silent = {step.id: step for step in variants["silent"].steps}
    assert [step.cube for step in variants["silent"].steps] == SILENT_CUBES
    silent_template = silent["patch"].inputs["document"]
    assert isinstance(silent_template, dict)
    assert validate_roles(silent_template["roles"])["sampler"]
    assert silent["comfy"].config["stages"][0]["graph_input"] == "graph"

    voice = {step.id: step for step in variants["voice"].steps}
    assert [step.cube for step in variants["voice"].steps] == VOICE_CUBES
    assert voice["mix"].config["audio_input"] == "audio"
    assert (
        Path(str(voice["mix"].inputs["audio"])).resolve()
        == (FIXTURE / "audio" / "track.mp3").resolve()
    )
    assert voice["check"].config["video"]["audio"] == "required"
    assert silent["check"].config["video"]["audio"] == "forbidden"


def test_ltx_variants_patch_parameters_by_roles_and_unpack_graph() -> None:
    variants = {variant.id: variant for variant in read_variants(_data(), FIXTURE)}
    for variant_id in ("silent", "voice"):
        steps = {step.id: step for step in variants[variant_id].steps}
        template = steps["patch"].inputs["document"]
        roles = validate_roles(template["roles"])
        config = steps["patch"].config
        rules = patch._parse_rules(config)
        item = CubeItem(key="k", inputs={"document": template})
        graph = patch._patch_item(item, rules, config.get("unpack"))
        assert "roles" not in graph
        assert graph[roles["video_latent"]]["inputs"]["width"] == 704
        assert graph[roles["video_latent"]]["inputs"]["height"] == 1280
        assert graph[roles["video_latent"]]["inputs"]["length"] == 97
        assert graph[roles["audio_latent"]]["inputs"]["frames_number"] == 97
        assert graph[roles["audio_latent"]]["inputs"]["frame_rate"] == 25
        assert graph[roles["prompt"]]["inputs"]["text"]
        assert graph[roles["negative"]]["inputs"]["text"]
        assert graph[roles["conditioning"]]["inputs"]["frame_rate"] == 25
        assert isinstance(graph[roles["sampler"]]["inputs"]["seed"], int)
        assert graph[roles["sampler"]]["inputs"]["cfg"] == 3.0
        assert graph[roles["output"]]["inputs"]["frame_rate"] == 25
        assert graph[roles["output"]]["inputs"]["filename_prefix"].startswith("dating_ltx_")
        assert graph[roles["output"]]["inputs"]["save_metadata"] is False
        parsed = comfy_config._parse_graph(graph, 1)
        assert set(parsed) == set(graph)
        _parse_cubes_for_steps(variants[variant_id].steps)


def _parse_cubes_for_steps(steps: Any) -> None:
    ctx = CubeContext(data_dir=FIXTURE, work_dir=FIXTURE)
    for step in steps:
        config = step.config
        if step.cube == "server":
            server._parse_profile(config)
        elif step.cube == "patch":
            patch._parse_rules(config)
        elif step.cube == "comfy":
            comfy_config._parse_stages(config)
        elif step.cube == "download":
            download._parse_targets(config, ctx)
        elif step.cube == "check":
            check._parse_config(config)
        elif step.cube == "llm":
            llm._parse_config(config)
        elif step.cube == "overlay":
            overlay._parse_config(config, ctx)
        elif step.cube == "sidecar":
            sidecar._parse_config(config)
        elif step.cube == "publish":
            publish._parse_config(config)
        else:
            pytest.fail(f"неизвестный кубик {step.cube}")


def test_ltx_variants_dry_run_plan_reports_steps_cubes_and_work_type() -> None:
    variants = read_variants(_data(), FIXTURE)
    plans = plan_variants(variants)
    assert {plan.variant_id for plan in plans} == {"silent", "voice"}
    expected = {"silent": SILENT_CUBES, "voice": VOICE_CUBES}
    for plan in plans:
        assert plan.type.value == "video"
        assert [step.cube for step in plan.steps] == expected[plan.variant_id]
        assert all(step.work_type for step in plan.steps)
    _parse_cubes_for_steps(variants[0].steps)
    _parse_cubes_for_steps(variants[1].steps)


@pytest.mark.parametrize("name", ["ltx_silent.json", "ltx_voice.json"])
def test_ltx_fixture_templates_have_roles_and_no_secrets(name: str) -> None:
    raw = (FIXTURE / name).read_text(encoding="utf-8")
    assert SECRET_RE.search(raw) is None
    template = json.loads(raw)
    roles = validate_roles(template["roles"])
    assert roles["video_latent"] in template["graph"]
    assert roles["audio_latent"] in template["graph"]


def _without_variant(data: dict[str, Any], keep: str) -> dict[str, Any]:
    copy = dict(data)
    copy["recipe"] = {"variants": {keep: data["recipe"]["variants"][keep]}}
    return copy


def test_silent_variant_needs_no_audio_track(tmp_path: Path) -> None:
    data = _without_variant(_data(), "silent")
    copy = tmp_path / "ltx"
    shutil.copytree(FIXTURE, copy)
    (copy / "audio" / "track.mp3").unlink()
    variants = read_variants(data, copy)
    assert [variant.id for variant in variants] == ["silent"]
    assert plan_variants(variants)[0].steps


def test_voice_variant_missing_track_raises_audio_error(tmp_path: Path) -> None:
    root, target = _copy_profile(tmp_path)
    (target / "audio" / "track.mp3").unlink()
    with pytest.raises(ProfileError, match="аудиодорожк"):
        read_variants(_data(), target)
    with pytest.raises(ProfileError, match="аудиодорожк"):
        load_profile("dating/ltx", root)


def test_voice_variant_with_track_loads_and_plans(tmp_path: Path) -> None:
    root, _ = _copy_profile(tmp_path)
    profile = load_profile("dating/ltx", root)
    assert {variant.id for variant in profile.variants} == {"silent", "voice"}
    assert plan_variants(profile.variants)


def test_voice_variant_audio_dir_fallback(tmp_path: Path) -> None:
    data = _data()
    voice = data["recipe"]["variants"]["voice"]
    steps = [step for step in voice["steps"] if step["cube"] not in {"overlay"}]
    data["recipe"]["variants"]["voice"] = {"type": "video", "steps": steps}
    copy = tmp_path / "ltx"
    shutil.copytree(FIXTURE, copy)
    assert [variant.id for variant in read_variants(data, copy)] == ["silent", "voice"]
    (copy / "audio" / "track.mp3").unlink()
    data = _without_variant(data, "voice")
    with pytest.raises(ProfileError, match="аудиодорожк"):
        read_variants(data, copy)


def test_legacy_audio_flag_semantics(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, "dating/profile_1", audio=False)
    silent = load_profile("dating/profile_1", root)
    assert silent.audio_tracks == ()

    root2 = tmp_path / "profiles2"
    make_profile(root2, "dating/profile_2", audio=True)
    (root2 / "dating" / "profile_2" / "audio" / "neutral_1.mp3").unlink()
    with pytest.raises(ProfileError, match="audio"):
        load_profile("dating/profile_2", root2)

    root3 = tmp_path / "profiles3"
    make_profile(root3, "dating/profile_3", audio=True)
    voice = load_profile("dating/profile_3", root3)
    assert len(voice.audio_tracks) == 1


def test_checks_reject_unsupported_video_formats() -> None:
    with pytest.raises(CubePermanentError):
        check._parse_config({"kind": "video", "video": {"formats": ["mp4"], "min_bytes": 1}})


def test_voice_audio_input_is_canonicalized_and_runs_overlay_in_other_work_dir(
    tmp_path: Path,
) -> None:
    import subprocess

    from PIL import ImageFont

    from content_factory.services.cubes._local import VideoFacts
    from content_factory.services.cubes.overlay import OverlayCube

    class _Ffmpeg:
        def __init__(self) -> None:
            self.commands: list[list[str]] = []

        def __call__(self, command: list[str]) -> object:
            self.commands.append(list(command))
            Path(command[-1]).write_bytes(b"rendered")
            return subprocess.CompletedProcess(command, 0, "", "")

    root, target = _copy_profile(tmp_path)
    variants = {variant.id: variant for variant in load_profile("dating/ltx", root).variants}
    voice = {step.id: step for step in variants["voice"].steps}
    mix = voice["mix"]
    expected_audio = (target / "audio" / "track.mp3").resolve()
    assert mix.inputs["audio"] == str(expected_audio)

    work = tmp_path / "other-work"
    work.mkdir()
    (work / "dating_ltx_voice.mp4").write_bytes(b"video")
    ctx = CubeContext(data_dir=tmp_path, work_dir=work)
    ffmpeg = _Ffmpeg()
    cube = OverlayCube(
        probe=lambda _path, timeout=None: VideoFacts(
            duration=5.0,
            width=704,
            height=1280,
            has_video=True,
            has_audio=False,
        ),
        ffmpeg=ffmpeg,
        font_loader=lambda source, size: ImageFont.load_default(size=max(1, int(size))),
    )
    item = CubeItem(key="a", inputs=mix.inputs)
    outcome = cube.run([item], mix.config, context=ctx).outcomes[0]
    assert outcome.status.value == "ok", outcome.reason
    assert any(str(expected_audio) in command for command in ffmpeg.commands)


def test_voice_explicit_audio_outside_audio_dir(tmp_path: Path) -> None:
    root, target = _copy_profile(tmp_path)
    assets = target / "assets"
    assets.mkdir()
    track = assets / "voice.mp3"
    (target / "audio" / "track.mp3").rename(track)
    (target / "audio").rmdir()
    yaml_path = target / "profile.yaml"
    text = yaml_path.read_text(encoding="utf-8").replace(
        "audio: audio/track.mp3", "audio: assets/voice.mp3"
    )
    yaml_path.write_text(text, encoding="utf-8")
    variants = {variant.id: variant for variant in load_profile("dating/ltx", root).variants}
    mix = {step.id: step for step in variants["voice"].steps}["mix"]
    assert mix.inputs["audio"] == str(track.resolve())
    assert plan_variants(tuple(variants.values()))


def test_ltx_sidecar_payload_passes_publish_validation(tmp_path: Path) -> None:
    data = _data()
    work = tmp_path / "work"
    work.mkdir()
    media = work / "clip.mp4"
    media.write_bytes(b"video")
    context = CubeContext(data_dir=tmp_path, work_dir=work)
    for variant in ("silent", "voice"):
        steps = {step["id"]: step for step in data["recipe"]["variants"][variant]["steps"]}
        sidecar_step = steps["sidecar"]
        item = CubeItem(
            key="a",
            inputs={"media": media, "payload": {"text": "Короткая подпись"}},
        )
        outcome = (
            sidecar.SidecarCube()
            .run(
                [item],
                sidecar_step["config"],
                context=context,
            )
            .outcomes[0]
        )
        assert outcome.status.value == "ok", outcome.reason
        payload = json.loads(Path(outcome.outputs["sidecar"]).read_text(encoding="utf-8"))
        assert payload["title"] == "Красивый вечерний закат над морем"
        config = publish._parse_config(steps["publish"]["config"])
        publish._validate_sidecar(payload, config)


def test_voice_external_step_audio_does_not_require_audio_dir(tmp_path: Path) -> None:
    data = _data()
    voice = data["recipe"]["variants"]["voice"]
    for step in voice["steps"]:
        if step["cube"] == "overlay":
            step["inputs"]["audio"] = {"$step": "server", "output": "server"}
    copy = tmp_path / "ltx"
    shutil.copytree(FIXTURE, copy)
    (copy / "audio" / "track.mp3").unlink()
    (copy / "audio").rmdir()
    variants = {variant.id: variant for variant in read_variants(data, copy)}
    mix = {step.id: step for step in variants["voice"].steps}["mix"]
    assert isinstance(mix.inputs["audio"], dict)
    assert plan_variants(tuple(variants.values()))
