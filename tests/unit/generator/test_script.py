"""CPU script producer: plan, silent source and ffmpeg cut."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from tests.unit.generator.helpers import make_profile

from content_factory.config.settings import GeneratorSettings
from content_factory.constants import CONTENT_DIR
from content_factory.exceptions.generator import OverlayError
from content_factory.schemas.generator.pipeline import (
    ArtifactKind,
    Layer,
    PipelineContext,
)
from content_factory.services.generator import script as script_module
from content_factory.services.generator.profiles import load_profile
from content_factory.services.generator.script import ScriptProducer

_RUN_ID = "20260101T000000Z"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_LOOKS = (
    "looks:\n"
    "  - id: night_glass\n"
    "    style: night_glass\n"
    "  - id: velvet\n"
    "    style: velvet\n"
    "  - id: graphite\n"
    "    style: graphite\n"
)


def _profile(tmp_path: Path) -> Any:
    root = tmp_path / "profiles"
    directory = make_profile(
        root,
        width=180,
        height=320,
        frames_jitter=20,
        hug_text=True,
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        extra={
            "frames": 100,
            "fps": 20,
            "size": 0.05,
            "block1_y": 0.2,
            "gap": 0.02,
            "keep_lines": True,
            "production": [{"producer": "script", "type": "video", "qa": ["mp4"]}],
        },
    )
    (directory / "looks.yaml").write_text(_LOOKS, encoding="utf-8")
    return load_profile("dating/profile_2", root)


def _context(tmp_path: Path, count: int = 3) -> PipelineContext:
    return PipelineContext(
        profiles=(SimpleNamespace(name="dating/profile_2"),),
        count=count,
        data_dir=tmp_path,
        settings=GeneratorSettings(output_dir=tmp_path / "generated", safety_enabled=False),
        run_id=_RUN_ID,
        now=_NOW,
    )


def _layer() -> Layer:
    return Layer("script", "script", (), ArtifactKind.VIDEO, ("mp4",))


def _background(size: tuple[int, int], look: Any, seed: int) -> Image.Image:
    del look, seed
    return Image.new("RGB", size, (10, 10, 12))


def _encoder(job: Any) -> None:
    # The real encoder opens the file itself; the parent dir is the producer's
    # job, so the test must not create it here.
    job.output.write_bytes(b"x" * 20_000)


def _producer(
    *,
    background: Any = _background,
    encoder: Any = _encoder,
) -> ScriptProducer:
    return ScriptProducer(background=background, encoder=encoder)


def test_script_plan_cycles_looks_and_jitters_frames(tmp_path: Path) -> None:
    _profile(tmp_path)

    artifacts = _producer().plan_layer(_layer(), _context(tmp_path))

    assert [artifact.item for artifact in artifacts] == [
        f"dating_profile_2_{_RUN_ID}_001.mp4",
        f"dating_profile_2_{_RUN_ID}_002.mp4",
        f"dating_profile_2_{_RUN_ID}_003.mp4",
    ]
    assert [artifact.meta["look_id"] for artifact in artifacts] == [
        "night_glass",
        "velvet",
        "graphite",
    ]
    assert all(80 <= int(artifact.meta["frames"]) <= 120 for artifact in artifacts)
    assert all(artifact.kind is ArtifactKind.VIDEO for artifact in artifacts)
    assert all(artifact.path.parent.name == "source" for artifact in artifacts)
    assert all(artifact.meta["width"] == 180 for artifact in artifacts)
    assert all(artifact.meta["height"] == 320 for artifact in artifacts)


def test_script_producer_creates_three_sources_and_no_stock(tmp_path: Path) -> None:
    _profile(tmp_path)

    artifacts = _producer().produce_layer(_layer(), (), _context(tmp_path))

    assert [artifact.meta["status"] for artifact in artifacts] == ["downloaded"] * 3
    for artifact in artifacts:
        assert artifact.path.parent.name == "source"
        assert artifact.path.is_file()
        assert artifact.meta["bytes"] > 0
    assert not list((tmp_path / "generated").rglob("text/*.json"))
    assert not (tmp_path / CONTENT_DIR / "dating" / "ru").exists()
    rotation = next((tmp_path / "generated").rglob("rotation.json"))
    assert '"last_look_id": "graphite"' in rotation.read_text(encoding="utf-8")


def test_script_producer_reuses_a_source_without_encoding_it_again(tmp_path: Path) -> None:
    _profile(tmp_path)
    calls: list[Any] = []

    def encoder(job: Any) -> None:
        calls.append(job)
        job.output.write_bytes(b"x" * 20_000)

    first = _producer(encoder=encoder).produce_layer(_layer(), (), _context(tmp_path, count=1))
    second = _producer(encoder=encoder).produce_layer(_layer(), (), _context(tmp_path, count=1))

    assert [item.meta["status"] for item in first] == ["downloaded"]
    assert [item.meta["status"] for item in second] == ["downloaded"]
    assert len(calls) == 1


def test_script_producer_fails_the_item_when_the_background_is_broken(tmp_path: Path) -> None:
    _profile(tmp_path)

    def background(size: tuple[int, int], look: Any, seed: int) -> Image.Image:
        del size, look, seed
        raise OverlayError("фон не нарисовался")

    artifacts = _producer(background=background).produce_layer(
        _layer(), (), _context(tmp_path, count=1)
    )

    assert [artifact.meta["status"] for artifact in artifacts] == ["failed"]
    assert "фон не нарисовался" in str(artifacts[0].meta["error"])
    assert not artifacts[0].path.exists()
    assert not (tmp_path / CONTENT_DIR / "dating" / "ru").exists()


def test_script_plan_rejects_unknown_background(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    directory = make_profile(root, width=180, height=320)
    (directory / "looks.yaml").write_text(
        "looks:\n  - id: paper\n    style: paper\n",
        encoding="utf-8",
    )

    with pytest.raises(Exception, match="style"):
        _producer().plan_layer(_layer(), _context(tmp_path, count=1))


def test_produce_one_creates_a_source_from_the_journal_values(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    run_dir = tmp_path / "generated" / "ru" / "dating_profile_2" / _RUN_ID
    filename = f"dating_profile_2_{_RUN_ID}_001.mp4"

    artifact = ScriptProducer(background=_background, encoder=_encoder).produce_one(
        profile,
        filename,
        run_dir,
        _context(tmp_path, count=1),
        look_id=profile.looks[0].id,
        seed=7,
        frames=100,
    )

    assert artifact.meta["status"] == "downloaded"
    assert artifact.path == run_dir / "source" / filename
    assert artifact.path.is_file()


def test_encode_builds_a_silent_command(tmp_path: Path, monkeypatch) -> None:
    captured: list[list[str]] = []
    monkeypatch.setattr(script_module, "run_media", lambda command: captured.append(command))
    job = script_module._EncodeJob(
        background=tmp_path / "background.png",
        output=tmp_path / "out.mp4",
        frames=100,
        fps=20,
        width=1080,
        height=1920,
    )

    script_module._encode(job)

    command = " ".join(captured[0])
    assert "d=100" in command
    assert "s=1080x1920" in command
    assert "-an" in command
    assert "-stream_loop" not in command
    assert "-map [a]" not in command
    assert "-t 5.000" in command
    assert str(job.output) in command
