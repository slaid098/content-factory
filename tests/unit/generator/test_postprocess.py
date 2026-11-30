"""Local text and assembly steps of one downloaded source."""

from __future__ import annotations

import json
import random
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.unit.generator.helpers import fixture_profile

from content_factory.db.generator_runs import DOWNLOADED, GeneratorItemRow
from content_factory.exceptions.generator import GeneratorError, QaError
from content_factory.schemas.generator.jade import CRITERIA, JadeVerdict
from content_factory.schemas.generator.text import DEFAULT_USER_MESSAGE
from content_factory.services.generator import media, postprocess

_PROFILE = "dating/profile_2"
_RUN_ID = "20260101T000000Z"
_NOW = "2026-01-01T00:00:00+00:00"
_FILE = f"dating_profile_2_{_RUN_ID}_001.mp4"


class _Writer:
    """Text model fake with a fixed list of answers."""

    def __init__(self, answers: list[str] | None = None) -> None:
        self.answers = answers or [
            "<result><block>Текст карточки</block><block>напиши мне</block></result>"
        ]
        self.calls = 0

    def write(self, system_prompt: str, user_prompt: str = DEFAULT_USER_MESSAGE) -> str:
        del system_prompt, user_prompt
        self.calls += 1
        return self.answers[min(self.calls, len(self.answers)) - 1]


class _ForbiddenWriter:
    """Text model fake that fails when the saved card is ignored."""

    def write(self, system_prompt: str, user_prompt: str = DEFAULT_USER_MESSAGE) -> str:
        del system_prompt, user_prompt
        raise AssertionError("a saved text must be reused")


def _verdict(passed: bool, *, score: int = 100) -> JadeVerdict:
    return JadeVerdict(
        score=score,
        scores=dict.fromkeys(CRITERIA, 10),
        reasons={},
        failed=() if passed else ("hook",),
    )


def _item(source: Path | None, *, frames: int | None = 119) -> GeneratorItemRow:
    return GeneratorItemRow(
        run_id=_RUN_ID,
        profile=_PROFILE,
        file=_FILE,
        producer="vast",
        type="video",
        look_id="c01",
        seed=7,
        frames=frames,
        status=DOWNLOADED,
        prompt_id="prompt-1",
        attempt=1,
        server_id=None,
        source_path=None if source is None else str(source),
        final_path=None,
        error=None,
        updated_at=_NOW,
    )


def _source(tmp_path: Path, name: str = _FILE) -> Path:
    path = tmp_path / "source" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"video")
    return path


def _run_dir(tmp_path: Path) -> Path:
    path = tmp_path / "generated" / "ru" / "dating_profile_2" / _RUN_ID
    path.mkdir(parents=True, exist_ok=True)
    return path


def _text_path(run_dir: Path) -> Path:
    return run_dir / "text" / f"{Path(_FILE).stem}.json"


def _patch_media(
    monkeypatch: pytest.MonkeyPatch,
    audios: list[Path | None],
    *,
    final_bytes: bytes = b"final",
) -> list[Path]:
    """Replace ffmpeg and ffprobe with fast local stand-ins."""
    mixes: list[Path] = []

    def mix(profile: object, card: object, source: Path, output: Path, audio: Path | None) -> None:
        del profile, card, source
        audios.append(audio)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(final_bytes)
        mixes.append(output)

    def check(path: Path, expected: float, expect_audio: bool = False) -> media._MediaInfo:
        del expected, expect_audio
        return media._MediaInfo(
            path=path,
            duration=4.96,
            width=512,
            height=896,
            has_video=True,
            has_audio=True,
            size=path.stat().st_size,
        )

    monkeypatch.setattr(postprocess.overlay, "mix", mix)
    monkeypatch.setattr(postprocess.qa, "check_video", check)
    return mixes


def test_make_text_handler_uses_the_jade_gate_only_for_a_jade_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []
    writer = object()
    judge = object()
    clients = iter([writer, judge])
    monkeypatch.setattr(postprocess.texts, "TextClient", lambda *args, **kwargs: next(clients))
    monkeypatch.setattr(
        postprocess.jade,
        "card_gate",
        lambda profile, judge: ("gate", profile, judge),
    )
    monkeypatch.setattr(
        postprocess,
        "write_text",
        lambda profile, item, run_dir, writer, gate, rng: calls.append(
            {"profile": profile, "item": item, "run_dir": run_dir, "writer": writer, "gate": gate}
        ),
    )
    handler = postprocess.make_text_handler(SimpleNamespace(judge_model="judge"))
    profile = SimpleNamespace(jade=True)
    item = object()

    handler(profile, item, Path("/tmp/run"))

    assert calls[0]["profile"] is profile
    assert calls[0]["item"] is item
    assert calls[0]["writer"] is writer
    assert calls[0]["gate"] == ("gate", profile, judge)


def test_make_text_handler_skips_the_gate_without_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer = object()
    gates: list[object] = []
    monkeypatch.setattr(postprocess.texts, "TextClient", lambda *args, **kwargs: writer)
    monkeypatch.setattr(postprocess.jade, "card_gate", lambda *args: pytest.fail("no gate"))
    monkeypatch.setattr(
        postprocess,
        "write_text",
        lambda profile, item, run_dir, writer, gate, rng: gates.append(gate),
    )
    handler = postprocess.make_text_handler(SimpleNamespace(judge_model="judge"))

    handler(SimpleNamespace(jade=False), object(), Path("/tmp/run"))

    assert gates == [None]


def test_make_assembly_handler_calls_assemble_with_the_data_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[object, object, Path, Path]] = []
    monkeypatch.setattr(
        postprocess,
        "assemble",
        lambda profile, item, run_dir, rng, data_dir: (
            seen.append((profile, item, run_dir, data_dir)) or Path("/tmp/final.mp4")
        ),
    )
    handler = postprocess.make_assembly_handler(Path("/tmp/app-data"))
    profile = object()
    item = object()

    result = handler(profile, item, Path("/tmp/run"))

    assert result == Path("/tmp/final.mp4")
    assert seen == [(profile, item, Path("/tmp/run"), Path("/tmp/app-data"))]


def test_write_text_saves_the_card(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _Writer()

    path = postprocess.write_text(
        profile, _item(_source(tmp_path)), _run_dir(tmp_path), writer, None, random.Random(1)
    )

    assert path == _text_path(_run_dir(tmp_path))
    assert path.is_file()
    assert writer.calls == 1
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert len(payload["blocks"]) == 2


def test_write_text_reuses_a_saved_card(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    run_dir = _run_dir(tmp_path)
    path = _text_path(run_dir)
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"blocks": [{"lines": ["Текст"]}, {"lines": ["напиши мне"]}]}),
        encoding="utf-8",
    )

    result = postprocess.write_text(
        profile, _item(_source(tmp_path)), run_dir, _ForbiddenWriter(), None, random.Random(1)
    )

    assert result == path


def test_write_text_passes_the_jade_gate_and_rewrites_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _Writer()
    verdicts = iter([_verdict(False, score=40), _verdict(True)])
    calls: list[bool] = []

    def gate(overlay: object) -> JadeVerdict:
        del overlay
        verdict = next(verdicts)
        calls.append(verdict.passed)
        return verdict

    monkeypatch.setattr(postprocess.texts.time, "sleep", lambda seconds: None)

    path = postprocess.write_text(
        profile, _item(_source(tmp_path)), _run_dir(tmp_path), writer, gate, random.Random(1)
    )

    assert path.is_file()
    assert writer.calls == 2
    assert calls == [False, True]


def test_write_text_raises_when_the_model_keeps_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from content_factory.exceptions.generator import TextError

    class _Broken:
        def write(self, system_prompt: str, user_prompt: str = DEFAULT_USER_MESSAGE) -> str:
            del system_prompt, user_prompt
            raise TextError("модель недоступна")

    profile = fixture_profile(tmp_path / "profiles")
    monkeypatch.setattr(postprocess.texts.time, "sleep", lambda seconds: None)

    with pytest.raises(TextError, match="модель недоступна"):
        postprocess.write_text(
            profile,
            _item(_source(tmp_path)),
            _run_dir(tmp_path),
            _Broken(),
            None,
            random.Random(1),
        )


def test_assemble_mixes_checks_and_publishes(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    run_dir = _run_dir(tmp_path)
    postprocess.write_text(
        profile, _item(_source(tmp_path)), run_dir, _Writer(), None, random.Random(1)
    )
    audios: list[Path | None] = []
    mixes = _patch_media(monkeypatch, audios)

    final = postprocess.assemble(
        profile, _item(_source(tmp_path)), run_dir, random.Random(1), tmp_path
    )

    assert final == run_dir / "final" / _FILE
    assert final.read_bytes() == b"final"
    assert mixes == [final]
    assert audios == [profile.audio_tracks[0]]
    assert (run_dir / "text" / f"{Path(_FILE).stem}.audio").is_file()
    assert (tmp_path / "content" / "dating" / "ru" / _FILE).read_bytes() == b"final"


def test_assemble_reuses_a_valid_final_without_mixing(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    run_dir = _run_dir(tmp_path)
    postprocess.write_text(
        profile, _item(_source(tmp_path)), run_dir, _Writer(), None, random.Random(1)
    )
    final = run_dir / "final" / _FILE
    final.parent.mkdir(parents=True)
    final.write_bytes(b"ready")

    def forbidden(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError("a valid final must not be mixed again")

    monkeypatch.setattr(postprocess.overlay, "mix", forbidden)
    monkeypatch.setattr(
        postprocess.qa,
        "check_video",
        lambda path, expected, expect_audio=False: media._MediaInfo(
            path=path,
            duration=expected,
            width=512,
            height=896,
            has_video=True,
            has_audio=True,
            size=path.stat().st_size,
        ),
    )

    published = postprocess.assemble(
        profile, _item(_source(tmp_path)), run_dir, random.Random(1), tmp_path
    )

    assert published == final
    assert final.read_bytes() == b"ready"
    assert (tmp_path / "content" / "dating" / "ru" / _FILE).read_bytes() == b"ready"


def test_assemble_remakes_an_invalid_final(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    run_dir = _run_dir(tmp_path)
    postprocess.write_text(
        profile, _item(_source(tmp_path)), run_dir, _Writer(), None, random.Random(1)
    )
    final = run_dir / "final" / _FILE
    final.parent.mkdir(parents=True)
    final.write_bytes(b"broken")
    audios: list[Path | None] = []
    mixes = _patch_media(monkeypatch, audios)

    def check(path: Path, expected: float, expect_audio: bool = False) -> media._MediaInfo:
        del expected, expect_audio
        if path.read_bytes() == b"broken":
            raise QaError("битый mp4")
        return media._MediaInfo(
            path=path,
            duration=4.96,
            width=512,
            height=896,
            has_video=True,
            has_audio=True,
            size=path.stat().st_size,
        )

    monkeypatch.setattr(postprocess.qa, "check_video", check)

    rebuilt = postprocess.assemble(
        profile, _item(_source(tmp_path)), run_dir, random.Random(1), tmp_path
    )

    assert rebuilt == final
    assert mixes == [final]
    assert final.read_bytes() == b"final"
    assert audios == [profile.audio_tracks[0]]


def test_assemble_rejects_a_final_that_fails_qa(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    run_dir = _run_dir(tmp_path)
    postprocess.write_text(
        profile, _item(_source(tmp_path)), run_dir, _Writer(), None, random.Random(1)
    )

    def mix(profile: object, card: object, source: Path, output: Path, audio: Path | None) -> None:
        del profile, card, source, audio
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"final")

    def reject(path: Path, expected: float, expect_audio: bool = False) -> media._MediaInfo:
        del expected, expect_audio
        raise QaError(f"битый mp4: {path}")

    monkeypatch.setattr(postprocess.overlay, "mix", mix)
    monkeypatch.setattr(postprocess.qa, "check_video", reject)

    with pytest.raises(QaError, match="битый mp4"):
        postprocess.assemble(profile, _item(_source(tmp_path)), run_dir, random.Random(1), tmp_path)

    assert not (tmp_path / "content" / "dating" / "ru" / _FILE).exists()


def test_assemble_reports_a_missing_source(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")

    with pytest.raises(postprocess.MissingSource, match="исходник не найден"):
        postprocess.assemble(
            profile,
            _item(tmp_path / "source" / "gone.mp4"),
            _run_dir(tmp_path),
            random.Random(1),
            tmp_path,
        )


def test_assemble_requires_frames_and_text(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    source = _source(tmp_path)

    with pytest.raises(GeneratorError, match="число кадров"):
        postprocess.assemble(
            profile, _item(source, frames=None), _run_dir(tmp_path), random.Random(1), tmp_path
        )

    with pytest.raises(GeneratorError, match="нет текста"):
        postprocess.assemble(profile, _item(source), _run_dir(tmp_path), random.Random(1), tmp_path)
