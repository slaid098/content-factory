"""LTX silent/voice recipe variants: templates, roles, dry-run plan, audio."""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.unit.generator.helpers import make_profile

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import production_items as queue
from content_factory.db import raw_pool as raw_pool_db
from content_factory.db.connection import connect
from content_factory.exceptions.cubes import CubePermanentError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import CubeContext, CubeItem, WorkType
from content_factory.services.cubes import (
    check,
    claim,
    comfy_config,
    download,
    llm,
    overlay,
    patch,
    publish,
    raw_pool,
    server,
    sidecar,
)
from content_factory.services.cubes.claim import ClaimCube
from content_factory.services.cubes.raw_pool import StashCube
from content_factory.services.cubes.recipe import plan_variants, read_variants
from content_factory.services.cubes.runner import EnqueueItem, enqueue_items
from content_factory.services.cubes.state import ItemStatePort
from content_factory.services.generator.profiles import load_profile
from content_factory.services.profiles import get_profile
from content_factory.services.profiles.registry import index_profile
from content_factory.services.steps.catalog import profile_variants
from content_factory.services.steps.recipe_tick import run_recipe_tick
from content_factory.services.suppliers import get_supplier

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ltx"
SUPPLIER_ID = "ltx"
SUPPLIER_DIR = FIXTURE / "suppliers" / SUPPLIER_ID
SECRET_RE = re.compile(r"(token|secret|api[_-]?key|password|bearer)", re.IGNORECASE)
SUPPLIER_CUBES = ["server", "patch", "comfy", "download", "stash"]
SILENT_CUBES = ["claim", "check", "overlay", "llm", "sidecar", "publish"]
VOICE_CUBES = ["claim", "overlay", "check", "llm", "sidecar", "publish"]
GENERATION_CUBES = frozenset({"server", "patch", "comfy", "download", "stash"})
_REQUIRED_ROLES = ("video_latent", "prompt", "conditioning", "sampler", "output")
_OPTIONAL_ROLES = ("audio_latent", "negative")
_CONFIG = GeneratorConfig(target=20, refill_at=2)
_NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def _validate_roles(raw: object) -> dict[str, str]:
    """Validate the node roles of an LTX template inside this test."""
    assert isinstance(raw, dict), "карта ролей workflow должна быть объектом"
    roles: dict[str, str] = {}
    for role, node in raw.items():
        if role not in (*_REQUIRED_ROLES, *_OPTIONAL_ROLES):
            continue
        assert isinstance(node, str) and node, f"роль {role!r} должна быть ID узла"
        roles[role] = node
    assert set(_REQUIRED_ROLES) <= set(roles), "в карте ролей нет обязательной роли"
    return roles


def _data() -> dict[str, Any]:
    return yaml.safe_load((FIXTURE / "profile.yaml").read_text(encoding="utf-8"))


def _install_supplier(data_dir: Path) -> Path:
    target = data_dir / "suppliers" / SUPPLIER_ID
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(SUPPLIER_DIR, target)
    return target


def _copy_profile(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "profiles"
    target = root / "dating" / "ltx"
    target.parent.mkdir(parents=True)
    target.mkdir()
    for path in FIXTURE.iterdir():
        if path.name == "suppliers":
            continue
        if path.is_dir():
            shutil.copytree(path, target / path.name)
        else:
            shutil.copy2(path, target / path.name)
    _install_supplier(tmp_path)
    return root, target


def test_ltx_variants_resolve_templates_by_file_marker(tmp_path: Path) -> None:
    variants = {variant.id: variant for variant in read_variants(_data(), FIXTURE)}
    assert set(variants) == {"silent", "voice"}

    silent = {step.id: step for step in variants["silent"].steps}
    assert variants["silent"].steps[0].id == "claim"
    assert silent["claim"].config == {"supplier": SUPPLIER_ID, "variant": "silent"}
    assert [step.cube for step in variants["silent"].steps] == SILENT_CUBES
    assert not GENERATION_CUBES & {step.cube for step in variants["silent"].steps}
    assert silent["check"].config["video"]["audio"] == "forbidden"
    assert silent["check"].inputs["media"] == {"$step": "claim", "output": "media"}
    assert silent["materialize"].cube == "overlay"
    assert silent["materialize"].inputs["media"] == {"$step": "check", "output": "media"}
    assert silent["materialize"].config == {"output": "dating_ltx_silent.mp4"}
    for step_id in ("signature", "sidecar", "publish"):
        assert silent[step_id].inputs["media"] == {"$step": "materialize", "output": "media"}

    voice = {step.id: step for step in variants["voice"].steps}
    assert variants["voice"].steps[0].id == "claim"
    assert voice["claim"].config == {"supplier": SUPPLIER_ID, "variant": "voice"}
    assert [step.cube for step in variants["voice"].steps] == VOICE_CUBES
    assert not GENERATION_CUBES & {step.cube for step in variants["voice"].steps}
    assert voice["mix"].config["audio_input"] == "audio"
    assert (
        Path(str(voice["mix"].inputs["audio"])).resolve()
        == (FIXTURE / "audio" / "track.mp3").resolve()
    )
    assert voice["check"].config["video"]["audio"] == "required"

    _install_supplier(tmp_path)
    supplier = get_supplier(tmp_path, SUPPLIER_ID)
    assert supplier.target >= 1
    assert 0 <= supplier.refill_at < supplier.target
    assert set(supplier.variants) == {"silent", "voice"}
    for variant_id in ("silent", "voice"):
        variant = supplier.variants[variant_id]
        steps = {step.id: step for step in variant.steps}
        assert [step.cube for step in variant.steps] == SUPPLIER_CUBES
        template = steps["patch"].inputs["document"]
        assert isinstance(template, dict)
        assert _validate_roles(template["roles"])["sampler"]
        assert steps["comfy"].config["stages"][0]["graph_input"] == "graph"
        assert steps["stash"].config == {"supplier_id": SUPPLIER_ID, "type": "video"}


def test_ltx_variants_patch_parameters_by_roles_and_unpack_graph(tmp_path: Path) -> None:
    variants = {variant.id: variant for variant in read_variants(_data(), FIXTURE)}
    _install_supplier(tmp_path)
    supplier = get_supplier(tmp_path, SUPPLIER_ID)
    for variant_id in ("silent", "voice"):
        steps = {step.id: step for step in supplier.variants[variant_id].steps}
        template = steps["patch"].inputs["document"]
        roles = _validate_roles(template["roles"])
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
        _parse_cubes_for_steps(supplier.variants[variant_id].steps, base=supplier.directory)
    for variant in variants.values():
        _parse_cubes_for_steps(variant.steps)


def _parse_cubes_for_steps(steps: Any, *, base: Path = FIXTURE) -> None:
    ctx = CubeContext(data_dir=base, work_dir=base)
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
        elif step.cube == "stash":
            raw_pool._parse_stash_config(config)
        elif step.cube == "claim":
            claim._parse_claim_config(config)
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


def test_ltx_variants_dry_run_plan_reports_steps_cubes_and_work_type(
    tmp_path: Path,
) -> None:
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

    _install_supplier(tmp_path)
    supplier = get_supplier(tmp_path, SUPPLIER_ID)
    supplier_plans = plan_variants(tuple(supplier.variants.values()))
    assert {plan.variant_id for plan in supplier_plans} == {"silent", "voice"}
    for plan in supplier_plans:
        assert plan.type.value == "video"
        assert [step.cube for step in plan.steps] == SUPPLIER_CUBES
        assert all(step.work_type for step in plan.steps)
    for variant in supplier.variants.values():
        _parse_cubes_for_steps(variant.steps, base=supplier.directory)


@pytest.mark.parametrize("name", ["ltx_silent.json", "ltx_voice.json"])
def test_ltx_fixture_templates_have_roles_and_no_secrets(name: str) -> None:
    raw = (SUPPLIER_DIR / name).read_text(encoding="utf-8")
    assert SECRET_RE.search(raw) is None
    template = json.loads(raw)
    roles = _validate_roles(template["roles"])
    assert roles["video_latent"] in template["graph"]
    assert roles["audio_latent"] in template["graph"]


def _without_variant(data: dict[str, Any], keep: str) -> dict[str, Any]:
    copy = dict(data)
    copy["recipe"] = {"variants": {keep: data["recipe"]["variants"][keep]}}
    return copy


def test_silent_variant_needs_no_audio_track(tmp_path: Path) -> None:
    root, target = _copy_profile(tmp_path)
    del root
    (target / "audio" / "track.mp3").unlink()
    data = _without_variant(_data(), "silent")
    variants = read_variants(data, target)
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
    root, target = _copy_profile(tmp_path)
    del root
    data = _data()
    voice = data["recipe"]["variants"]["voice"]
    steps = [step for step in voice["steps"] if step["cube"] not in {"overlay"}]
    data["recipe"]["variants"]["voice"] = {"type": "video", "steps": steps}
    assert [variant.id for variant in read_variants(data, target)] == ["silent", "voice"]
    (target / "audio" / "track.mp3").unlink()
    data = _without_variant(data, "voice")
    with pytest.raises(ProfileError, match="аудиодорожк"):
        read_variants(data, target)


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
    assert mix.inputs["media"] == {"$step": "claim", "output": "media"}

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
    item = CubeItem(
        key="a",
        inputs={**mix.inputs, "media": str(work / "dating_ltx_voice.mp4")},
    )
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


def test_silent_materialize_sidecar_and_publish_keep_raw_pool_unchanged(
    tmp_path: Path,
) -> None:
    import subprocess

    from content_factory.services.cubes._local import VideoFacts
    from content_factory.services.cubes.overlay import OverlayCube

    _, _ = _copy_profile(tmp_path)
    index_profile(tmp_path, "dating/ltx")
    profile = load_profile("dating/ltx", tmp_path / "profiles")
    variants = {variant.id: variant for variant in profile.variants}
    silent = {step.id: step for step in variants["silent"].steps}
    connection = _connection(tmp_path)
    try:
        stashed = _stash(
            connection,
            tmp_path,
            variant_id="silent",
            item_key="raw-silent",
            name="silent.mp4",
            content=b"raw-silent-video",
        )
        raw_media = Path(stashed.outputs["media"])
        assert raw_media.is_file()
        raw_before = _raw_snapshot(tmp_path)
        assert raw_before == {raw_media.relative_to(tmp_path).as_posix(): b"raw-silent-video"}

        work = tmp_path / "work" / "dating" / "ltx"
        work.mkdir(parents=True)
        context = CubeContext(data_dir=tmp_path, work_dir=work)
        commands: list[list[str]] = []

        def fake_ffmpeg(command: list[str]) -> object:
            commands.append(list(command))
            Path(command[-1]).write_bytes(b"materialized-silent-video")
            return subprocess.CompletedProcess(command, 0, "", "")

        materialize = OverlayCube(
            probe=lambda _path, timeout=None: VideoFacts(
                duration=5.0,
                width=704,
                height=1280,
                has_video=True,
                has_audio=False,
            ),
            ffmpeg=fake_ffmpeg,
        )
        materialize_outcome = materialize.run(
            [CubeItem(key="item-1", inputs={"media": str(raw_media)})],
            silent["materialize"].config,
            context=context,
        ).outcomes[0]
        assert materialize_outcome.status.value == "ok", materialize_outcome.reason
        materialized = Path(materialize_outcome.outputs["media"])
        assert materialized == (work / "dating_ltx_silent.mp4").resolve()
        assert materialized.read_bytes() == b"materialized-silent-video"
        assert commands and "-an" in commands[0]
        assert _raw_snapshot(tmp_path) == raw_before
        assert not raw_media.with_suffix(".json").exists()

        sidecar_outcome = (
            sidecar.SidecarCube()
            .run(
                [
                    CubeItem(
                        key="item-1",
                        inputs={
                            "media": str(materialized),
                            "payload": {
                                "type": "video",
                                "language": "ru",
                                "title": "Красивый вечерний закат над морем",
                            },
                        },
                    )
                ],
                silent["sidecar"].config,
                context=context,
            )
            .outcomes[0]
        )
        assert sidecar_outcome.status.value == "ok", sidecar_outcome.reason
        sidecar_path = Path(sidecar_outcome.outputs["sidecar"])
        assert sidecar_path == materialized.with_suffix(".json")
        assert sidecar_path.is_file()
        assert _raw_snapshot(tmp_path) == raw_before
        assert not raw_media.with_suffix(".json").exists()

        publish_outcome = (
            publish.PublishCube()
            .run(
                [
                    CubeItem(
                        key="item-1",
                        inputs={
                            "media": str(materialized),
                            "sidecar": str(sidecar_path),
                        },
                    )
                ],
                silent["publish"].config,
                context=context,
            )
            .outcomes[0]
        )
        assert publish_outcome.status.value == "ok", publish_outcome.reason
        destination = tmp_path / "content" / "dating" / "ru" / "dating_ltx_silent.mp4"
        assert destination.read_bytes() == b"materialized-silent-video"
        assert destination.with_suffix(".json").is_file()
        assert _raw_snapshot(tmp_path) == raw_before
        assert not raw_media.with_suffix(".json").exists()
    finally:
        connection.close()


def test_voice_external_step_audio_does_not_require_audio_dir(tmp_path: Path) -> None:
    data = _data()
    voice = data["recipe"]["variants"]["voice"]
    for step in voice["steps"]:
        if step["cube"] == "overlay":
            step["inputs"]["audio"] = {"$step": "claim", "output": "media"}
    root, target = _copy_profile(tmp_path)
    del root
    (target / "audio" / "track.mp3").unlink()
    (target / "audio").rmdir()
    variants = {variant.id: variant for variant in read_variants(data, target)}
    mix = {step.id: step for step in variants["voice"].steps}["mix"]
    assert isinstance(mix.inputs["audio"], dict)
    assert plan_variants(tuple(variants.values()))


class _FakeStatePort:
    def __init__(self, connection: Any) -> None:
        self.connection = connection
        self.now = _NOW
        self.checkpoints: list[tuple[str, dict[str, Any]]] = []

    def checkpoint(self, item_key: str, state: dict[str, Any], **_: Any) -> bool:
        self.checkpoints.append((item_key, dict(state)))
        return True


def _connection(data_dir: Path) -> Any:
    return connect(data_dir / DB_DIR / DB_FILENAME)


def _raw_snapshot(data_dir: Path) -> dict[str, bytes]:
    raw = data_dir / "raw"
    return {
        path.relative_to(data_dir).as_posix(): path.read_bytes()
        for path in sorted(raw.rglob("*"))
        if path.is_file()
    }


def _stash(
    connection: Any,
    data_dir: Path,
    *,
    variant_id: str,
    item_key: str,
    name: str,
    content: bytes,
) -> Any:
    work = data_dir / "incoming" / variant_id
    work.mkdir(parents=True, exist_ok=True)
    source = work / name
    source.write_bytes(content)
    context = CubeContext(
        data_dir=data_dir,
        work_dir=work,
        state=ItemStatePort(_connection=connection, _now=_NOW),
        variant_id=variant_id,
        owner_id=f"supplier/{SUPPLIER_ID}",
        content_type="video",
    )
    outcome = (
        StashCube()
        .run(
            [CubeItem(key=item_key, inputs={"media": str(source)})],
            {"supplier_id": SUPPLIER_ID, "type": "video"},
            context=context,
        )
        .outcomes[0]
    )
    assert outcome.status.value == "ok", outcome.reason
    return outcome


def _claim_tick(connection: Any, data_dir: Path, profile_id: str) -> Any:
    return run_recipe_tick(
        connection,
        data_dir=data_dir,
        work_type=WorkType.LOCAL,
        config=_CONFIG,
        scheduled=False,
        profile=profile_id,
        step="claim",
        now=_NOW,
    )


def _failed_rows(connection: Any) -> int:
    row = connection.execute(
        "SELECT COUNT(*) FROM production_items WHERE status = 'failed'"
    ).fetchone()
    assert row is not None
    return int(row[0])


def test_ltx_claim_matches_supplier_variants_retries_and_is_idempotent(
    tmp_path: Path,
) -> None:
    _copy_profile(tmp_path)
    index_profile(tmp_path, "dating/ltx")
    profile = get_profile(tmp_path, "dating/ltx")
    variants = profile_variants(profile)
    assert [variant.id for variant in variants] == ["silent", "voice"]
    connection = _connection(tmp_path)
    try:
        enqueue_items(
            connection,
            profile.id,
            variants,
            [EnqueueItem(item_key="item-1", inputs={}, state={})],
            _NOW,
        )
        voice = _stash(
            connection,
            tmp_path,
            variant_id="voice",
            item_key="raw-voice",
            name="voice.mp4",
            content=b"voice-only",
        )
        voice_again = _stash(
            connection,
            tmp_path,
            variant_id="voice",
            item_key="raw-voice",
            name="voice.mp4",
            content=b"voice-only",
        )
        assert voice_again.outputs == voice.outputs
        assert raw_pool_db.count_raw_items(connection, supplier_id=SUPPLIER_ID) == 1

        _claim_tick(connection, tmp_path, profile.id)
        silent_row = queue.get_item(
            connection,
            profile_id=profile.id,
            variant_id="silent",
            item_key="item-1",
            step_id="claim",
        )
        voice_row = queue.get_item(
            connection,
            profile_id=profile.id,
            variant_id="voice",
            item_key="item-1",
            step_id="claim",
        )
        assert silent_row is not None
        assert voice_row is not None
        assert silent_row.status == queue.STATUS_QUEUED
        assert silent_row.reason == "no raw items for supplier ltx"
        assert voice_row.status == queue.STATUS_DONE
        assert voice_row.outputs["raw_id"] == voice.outputs["raw_id"]
        assert voice_row.outputs["supplier_id"] == SUPPLIER_ID
        assert voice_row.outputs["variant_id"] == "voice"
        assert voice_row.outputs["type"] == "video"
        assert voice_row.state["claim"] == {
            "raw_id": voice.outputs["raw_id"],
            "supplier_id": SUPPLIER_ID,
            "claim_index": 1,
        }
        assert raw_pool_db.count_claims(connection, voice.outputs["raw_id"]) == 1
        assert raw_pool_db.list_raw_items(connection, supplier_variant_id="silent") == []
        voice_mix = queue.get_item(
            connection,
            profile_id=profile.id,
            variant_id="voice",
            item_key="item-1",
            step_id="mix",
        )
        assert voice_mix is not None and voice_mix.status == queue.STATUS_QUEUED
        assert (
            queue.get_item(
                connection,
                profile_id=profile.id,
                variant_id="silent",
                item_key="item-1",
                step_id="check",
            )
            is None
        )
        assert _failed_rows(connection) == 0

        silent = _stash(
            connection,
            tmp_path,
            variant_id="silent",
            item_key="raw-silent",
            name="silent.mp4",
            content=b"silent-first",
        )
        silent_again = _stash(
            connection,
            tmp_path,
            variant_id="silent",
            item_key="raw-silent",
            name="silent.mp4",
            content=b"silent-first",
        )
        assert silent_again.outputs == silent.outputs
        assert raw_pool_db.count_raw_items(connection, supplier_id=SUPPLIER_ID) == 2
        assert len(raw_pool_db.list_raw_items(connection, supplier_variant_id="silent")) == 1

        _claim_tick(connection, tmp_path, profile.id)
        silent_row = queue.get_item(
            connection,
            profile_id=profile.id,
            variant_id="silent",
            item_key="item-1",
            step_id="claim",
        )
        assert silent_row is not None
        assert silent_row.status == queue.STATUS_DONE
        assert silent_row.outputs["raw_id"] == silent.outputs["raw_id"]
        assert silent_row.outputs["supplier_id"] == SUPPLIER_ID
        assert silent_row.outputs["variant_id"] == "silent"
        assert silent_row.outputs["type"] == "video"
        assert silent_row.outputs["claim_index"] == 1
        assert silent_row.state["claim"] == {
            "raw_id": silent.outputs["raw_id"],
            "supplier_id": SUPPLIER_ID,
            "claim_index": 1,
        }
        silent_check = queue.get_item(
            connection,
            profile_id=profile.id,
            variant_id="silent",
            item_key="item-1",
            step_id="check",
        )
        assert silent_check is not None and silent_check.status == queue.STATUS_QUEUED
        assert _failed_rows(connection) == 0

        silent_config = {step.id: step for step in variants[0].steps}["claim"].config
        port = _FakeStatePort(connection)
        context = CubeContext(
            data_dir=tmp_path,
            work_dir=tmp_path,
            state=port,
            owner_id=profile.id,
            variant_id="silent",
            content_type="video",
        )
        repeated = (
            ClaimCube()
            .run(
                [CubeItem(key="item-1", state=silent_row.state)],
                silent_config,
                context=context,
            )
            .outcomes[0]
        )
        assert repeated.status.value == "ok", repeated.reason
        assert repeated.outputs["raw_id"] == silent.outputs["raw_id"]
        assert repeated.outputs["claim_index"] == 1
        assert raw_pool_db.count_claims(connection, silent.outputs["raw_id"]) == 1

        second_silent = _stash(
            connection,
            tmp_path,
            variant_id="silent",
            item_key="raw-silent-2",
            name="silent2.mp4",
            content=b"silent-second",
        )
        enqueue_items(
            connection,
            profile.id,
            variants,
            [EnqueueItem(item_key="item-2", inputs={}, state={})],
            _NOW,
            selected_variants=["silent"],
        )
        _claim_tick(connection, tmp_path, profile.id)
        new_row = queue.get_item(
            connection,
            profile_id=profile.id,
            variant_id="silent",
            item_key="item-2",
            step_id="claim",
        )
        assert new_row is not None
        assert new_row.status == queue.STATUS_DONE
        assert new_row.outputs["raw_id"] == second_silent.outputs["raw_id"]
        assert new_row.outputs["claim_index"] == 1
        old_row = queue.get_item(
            connection,
            profile_id=profile.id,
            variant_id="silent",
            item_key="item-1",
            step_id="claim",
        )
        assert old_row is not None
        assert old_row.outputs["raw_id"] == silent.outputs["raw_id"]
        assert old_row.outputs["claim_index"] == 1
        assert len(raw_pool_db.list_raw_items(connection, supplier_variant_id="silent")) == 2
        assert not (tmp_path / "content").exists()
        for raw in raw_pool_db.list_raw_items(connection, supplier_id=SUPPLIER_ID):
            assert raw.path.startswith(f"raw/{SUPPLIER_ID}/")
            assert (tmp_path / raw.path).is_file()
    finally:
        connection.close()
