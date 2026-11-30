"""CPU script producer: plan, publication, failure isolation and ffmpeg cut."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from tests.unit.generator.helpers import make_profile

from content_factory.config.settings import GeneratorSettings
from content_factory.constants import CONTENT_DIR
from content_factory.exceptions.generator import TextError
from content_factory.schemas.generator.jade import CRITERIA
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


class _Writer:
    """Text model port returning one card with a unique title per call."""

    def __init__(self) -> None:
        self.calls = 0

    def write(self, system_prompt: str, user_prompt: str = "") -> str:
        del system_prompt, user_prompt
        self.calls += 1
        return f"<result><block>ЗАГОЛОВОК {self.calls}</block><block>Факт\nПанч</block></result>"


class _RepeatWriter:
    """Text model port that walks a list of titles, repeating the last one."""

    def __init__(self, titles: list[str]) -> None:
        self._titles = titles
        self.calls = 0

    def write(self, system_prompt: str, user_prompt: str = "") -> str:
        del system_prompt, user_prompt
        title = self._titles[min(self.calls, len(self._titles) - 1)]
        self.calls += 1
        return f"<result><block>{title}</block><block>Факт\nПанч</block></result>"


class _FailingWriter:
    """Text model port that never answers."""

    def write(self, system_prompt: str, user_prompt: str = "") -> str:
        del system_prompt, user_prompt
        raise TextError("модель недоступна")


class _Judge:
    """Judge port returning the queued scores as the rubric JSON."""

    def __init__(self, scores: list[dict[str, int]]) -> None:
        self._scores = scores
        self.calls = 0

    def write(self, system_prompt: str, user_prompt: str = "") -> str:
        del system_prompt, user_prompt
        self.calls += 1
        return json.dumps({"scores": self._scores.pop(0), "reasons": {}})


def _profile(tmp_path: Path, *, jade: bool = True) -> Any:
    root = tmp_path / "profiles"
    extra: dict[str, Any] = {
        "frames": 100,
        "fps": 20,
        "size": 0.05,
        "block1_y": 0.2,
        "gap": 0.02,
        "keep_lines": True,
        "production": [{"producer": "script", "type": "video", "qa": ["mp4"]}],
    }
    if jade:
        extra["jade"] = True
    directory = make_profile(
        root,
        width=180,
        height=320,
        frames_jitter=20,
        hug_text=True,
        extra=extra,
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


def _renderer(profile: Any, overlay: Any) -> Image.Image:
    del overlay
    return Image.new("RGBA", (profile.width, profile.height), (0, 0, 0, 0))


def _encoder(job: Any) -> None:
    # The real encoder opens the file itself; the parent dir is the producer's
    # job, so the test must not create it here.
    job.output.write_bytes(b"x" * 20_000)


def _producer(writer: Any = None, judge: Any = None) -> ScriptProducer:
    return ScriptProducer(
        writer=writer or _Writer(),
        judge=judge,
        background=_background,
        renderer=_renderer,
        encoder=_encoder,
    )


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
    assert all(artifact.meta["width"] == 180 for artifact in artifacts)
    assert all(artifact.meta["height"] == 320 for artifact in artifacts)


def test_script_producer_publishes_three_videos(tmp_path: Path, monkeypatch) -> None:
    _profile(tmp_path)
    monkeypatch.setattr(script_module, "check_video", lambda *args, **kwargs: None)

    artifacts = _producer().produce_layer(_layer(), (), _context(tmp_path))

    assert [artifact.meta["status"] for artifact in artifacts] == ["done"] * 3
    for artifact in artifacts:
        assert artifact.path.is_file()
        assert artifact.meta["duration"] > 0
        stock = tmp_path / CONTENT_DIR / "dating" / "ru" / artifact.item
        assert stock.is_file()
    text_files = list((tmp_path / "generated").rglob("text/*.json"))
    assert len(text_files) == 3
    rotation = next((tmp_path / "generated").rglob("rotation.json"))
    assert '"last_look_id": "graphite"' in rotation.read_text(encoding="utf-8")


def test_script_producer_asks_again_when_the_title_repeats(tmp_path: Path, monkeypatch) -> None:
    _profile(tmp_path)
    monkeypatch.setattr(script_module, "check_video", lambda *args, **kwargs: None)
    writer = _RepeatWriter(["ПЕРВЫЙ", "ПЕРВЫЙ", "ВТОРОЙ"])

    artifacts = _producer(writer).produce_layer(_layer(), (), _context(tmp_path, count=2))

    assert [artifact.meta["status"] for artifact in artifacts] == ["done", "done"]
    assert writer.calls == 3
    titles = set()
    for path in (tmp_path / "generated").rglob("text/*.json"):
        titles.add(json.loads(path.read_text(encoding="utf-8"))["blocks"][0]["lines"][0])
    assert titles == {"ПЕРВЫЙ", "ВТОРОЙ"}


def test_script_producer_rewrites_a_card_rejected_by_jade(tmp_path: Path, monkeypatch) -> None:
    _profile(tmp_path)
    monkeypatch.setattr(script_module, "check_video", lambda *args, **kwargs: None)
    writer = _Writer()
    judge = _Judge([dict.fromkeys(CRITERIA, 5), dict.fromkeys(CRITERIA, 9)])

    artifacts = _producer(writer, judge).produce_layer(_layer(), (), _context(tmp_path, count=1))

    assert [artifact.meta["status"] for artifact in artifacts] == ["done"]
    assert writer.calls == 2
    assert judge.calls == 2


def test_script_producer_skips_jade_for_a_profile_without_the_flag(
    tmp_path: Path, monkeypatch
) -> None:
    _profile(tmp_path, jade=False)
    monkeypatch.setattr(script_module, "check_video", lambda *args, **kwargs: None)
    writer = _Writer()
    judge = _Judge([dict.fromkeys(CRITERIA, 5)])

    artifacts = _producer(writer, judge).produce_layer(_layer(), (), _context(tmp_path, count=1))

    assert [artifact.meta["status"] for artifact in artifacts] == ["done"]
    assert writer.calls == 1
    assert judge.calls == 0


def test_script_producer_marks_text_failure_without_publication(
    tmp_path: Path, monkeypatch
) -> None:
    _profile(tmp_path)
    monkeypatch.setattr(script_module, "check_video", lambda *args, **kwargs: None)

    artifacts = _producer(_FailingWriter()).produce_layer(_layer(), (), _context(tmp_path))

    assert all(artifact.meta["status"] == "failed" for artifact in artifacts)
    assert all(not artifact.path.exists() for artifact in artifacts)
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


def test_encode_builds_a_looped_audio_command(tmp_path: Path, monkeypatch) -> None:
    captured: list[list[str]] = []
    monkeypatch.setattr(script_module, "run_media", lambda command: captured.append(command))
    job = script_module._EncodeJob(
        background=tmp_path / "background.png",
        card=tmp_path / "card.png",
        audio=tmp_path / "music.mp3",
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
    assert "-stream_loop -1" in command
    assert "-map [a]" in command
    assert "-t 5.000" in command
    assert str(job.output) in command
