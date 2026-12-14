"""Local text and assembly steps of one downloaded source."""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageFont
from tests.unit.generator.helpers import fixture_profile, make_profile

from content_factory.constants import DB_DIR, DB_FILENAME, SOURCES_DIR
from content_factory.db import uniq, uniq_qc
from content_factory.db.connection import connect
from content_factory.db.generator_runs import DOWNLOADED, GeneratorItemRow
from content_factory.db.sources import upsert_source
from content_factory.db.stock import load_uniqueization
from content_factory.exceptions.generator import GeneratorError, QaError
from content_factory.schemas.generator.jade import CRITERIA, JadeSettings, JadeVerdict
from content_factory.schemas.generator.text import DEFAULT_USER_MESSAGE, TextProvenance
from content_factory.schemas.generator.uniqueizer import SourceCandidate
from content_factory.schemas.stock.uniqueization import copy_id_for
from content_factory.services.generator import load_profile, media, postprocess
from content_factory.services.generator.jade import rubric_text
from content_factory.services.generator.profiles import text_prompt

_PROFILE = "dating/profile_2"
_RUN_ID = "20260101T000000Z"
_NOW = "2026-01-01T00:00:00+00:00"
_FILE = f"dating_profile_2_{_RUN_ID}_001.mp4"
_FILE2 = f"dating_profile_2_{_RUN_ID}_002.mp4"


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


def _settings() -> SimpleNamespace:
    return SimpleNamespace(model="writer-model", judge_model="judge-model")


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


_PHOTO = f"dating_profile_2_{_RUN_ID}_001.jpg"


def _photo_profile(tmp_path: Path) -> object:
    make_profile(
        tmp_path / "profiles",
        width=544,
        height=960,
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo", "qa": ["image"]}],
    )
    return load_profile("dating/profile_2", tmp_path / "profiles")


def _photo_item(source: Path | None) -> GeneratorItemRow:
    return GeneratorItemRow(
        run_id=_RUN_ID,
        profile=_PROFILE,
        file=_PHOTO,
        producer="card",
        type="photo",
        look_id=None,
        seed=None,
        frames=None,
        status=DOWNLOADED,
        prompt_id=None,
        attempt=0,
        server_id=None,
        source_path=None if source is None else str(source),
        final_path=None,
        error=None,
        updated_at=_NOW,
    )


def _photo_source(tmp_path: Path) -> Path:
    path = tmp_path / "source" / _PHOTO
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (544, 960), "#FFFFFF").save(path, format="JPEG")
    return path


def _patch_font(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the fixture font file with a real built-in font."""
    monkeypatch.setattr(
        postprocess.overlay,
        "_load_font",
        lambda path, size: ImageFont.load_default(size=size),
    )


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
        "write_text_result",
        lambda profile, item, run_dir, writer, gate, rng, **kwargs: calls.append(
            {"profile": profile, "item": item, "run_dir": run_dir, "writer": writer, "gate": gate}
        ),
    )
    handler = postprocess.make_text_handler(SimpleNamespace(model="writer", judge_model="judge"))
    profile = SimpleNamespace(jade=JadeSettings(), text_model=None)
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
        "write_text_result",
        lambda profile, item, run_dir, writer, gate, rng, **kwargs: gates.append(gate),
    )
    handler = postprocess.make_text_handler(SimpleNamespace(model="writer", judge_model="judge"))

    handler(SimpleNamespace(jade=None, text_model=None), object(), Path("/tmp/run"))

    assert gates == [None]


def test_make_text_handler_requires_the_gate_without_a_jade_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A text pipeline always judges its card, even with ``jade: false``."""
    writer = object()
    judge = object()
    clients = iter([writer, judge])
    monkeypatch.setattr(postprocess.texts, "TextClient", lambda *args, **kwargs: next(clients))
    monkeypatch.setattr(
        postprocess.jade,
        "card_gate",
        lambda profile, judge: ("gate", profile, judge),
    )
    gates: list[object] = []
    monkeypatch.setattr(
        postprocess,
        "write_text_result",
        lambda profile, item, run_dir, writer, gate, rng, **kwargs: gates.append(gate),
    )
    handler = postprocess.make_text_handler(
        SimpleNamespace(model="writer", judge_model="judge"),
        require_gate=True,
    )
    profile = SimpleNamespace(jade=None, text_model=None)

    handler(profile, object(), Path("/tmp/run"))

    assert gates == [("gate", profile, judge)]


def test_make_text_handler_uses_the_profile_writer_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[str | None] = []
    default = object()
    judge = object()
    override = object()
    by_model = {None: default, "judge": judge, "ergo": override}

    def client(*args: object, **kwargs: object) -> object:
        del args
        model = kwargs.get("model")
        created.append(model if isinstance(model, str) else None)
        return by_model[model if isinstance(model, str) else None]

    monkeypatch.setattr(postprocess.texts, "TextClient", client)
    monkeypatch.setattr(postprocess.jade, "card_gate", lambda *args: None)
    seen: list[object] = []
    monkeypatch.setattr(
        postprocess,
        "write_text_result",
        lambda profile, item, run_dir, writer, gate, rng, **kwargs: seen.append(writer),
    )
    handler = postprocess.make_text_handler(SimpleNamespace(model="writer", judge_model="judge"))

    handler(SimpleNamespace(jade=None, text_model="ergo"), object(), Path("/tmp/run"))
    handler(SimpleNamespace(jade=None, text_model="ergo"), object(), Path("/tmp/run"))
    handler(SimpleNamespace(jade=None, text_model=None), object(), Path("/tmp/run"))

    assert seen == [override, override, default]
    assert created == [None, "judge", "ergo"]


def test_make_text_handler_uses_and_reuses_the_profile_judge_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[str | None] = []
    writer = object()
    default_judge = object()
    judges: dict[str | None, object] = {None: default_judge, "judge": default_judge}

    def client(*args: object, **kwargs: object) -> object:
        del args
        if kwargs.get("temperature") != 0.0:
            return writer
        model = kwargs.get("model")
        key = model if isinstance(model, str) else None
        created.append(key)
        return judges.setdefault(key, object())

    monkeypatch.setattr(postprocess.texts, "TextClient", client)
    monkeypatch.setattr(postprocess.jade, "card_gate", lambda profile, judge: judge)
    gates: list[object] = []
    monkeypatch.setattr(
        postprocess,
        "write_text_result",
        lambda profile, item, run_dir, writer, gate, rng, **kwargs: gates.append(gate),
    )
    handler = postprocess.make_text_handler(SimpleNamespace(model="writer", judge_model="judge"))
    cheap = SimpleNamespace(jade=JadeSettings(model="cheap"), text_model=None)
    other = SimpleNamespace(jade=JadeSettings(model="other"), text_model=None)
    default = SimpleNamespace(jade=JadeSettings(), text_model=None)

    handler(cheap, object(), Path("/tmp/run"))
    handler(cheap, object(), Path("/tmp/run"))
    handler(default, object(), Path("/tmp/run"))
    handler(other, object(), Path("/tmp/run"))

    assert created == ["judge", "cheap", "other"]
    assert gates[0] is gates[1]
    assert gates[0] is not default_judge
    assert gates[2] is default_judge
    assert gates[3] is not gates[0]


def test_make_text_handler_records_provenance_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_profile(tmp_path / "profiles", extra={"jade": True})
    profile = load_profile("dating/profile_2", tmp_path / "profiles")
    writer = _Writer()
    monkeypatch.setattr(postprocess.texts, "TextClient", lambda *args, **kwargs: writer)
    monkeypatch.setattr(
        postprocess.jade,
        "card_gate",
        lambda profile, judge: lambda _: _verdict(True),
    )
    records: list[TextProvenance] = []

    handler = postprocess.make_text_handler(_settings(), record=records.append)
    handler(profile, _item(_source(tmp_path)), _run_dir(tmp_path))
    handler(profile, _item(_source(tmp_path)), _run_dir(tmp_path))

    assert len(records) == 1
    assert records[0].file == _FILE
    assert records[0].judge_model == "judge-model"
    assert records[0].verdict_score == 100
    assert writer.calls == 1


def test_make_assembly_handler_sends_a_video_to_assemble_video(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[object, object, Path, Path]] = []
    monkeypatch.setattr(
        postprocess,
        "assemble_video",
        lambda profile, item, run_dir, rng, data_dir: (
            seen.append((profile, item, run_dir, data_dir)) or Path("/tmp/final.mp4")
        ),
    )
    handler = postprocess.make_assembly_handler(Path("/tmp/app-data"))
    profile = object()
    item = SimpleNamespace(type="video", file="a.mp4")

    result = handler(profile, item, Path("/tmp/run"))

    assert result == Path("/tmp/final.mp4")
    assert seen == [(profile, item, Path("/tmp/run"), Path("/tmp/app-data"))]


def test_make_assembly_handler_sends_a_photo_to_assemble_photo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[object, object, Path, Path]] = []
    monkeypatch.setattr(
        postprocess,
        "assemble_photo",
        lambda profile, item, run_dir, data_dir: (
            seen.append((profile, item, run_dir, data_dir)) or Path("/tmp/final.jpg")
        ),
    )
    handler = postprocess.make_assembly_handler(Path("/tmp/app-data"))
    profile = object()
    item = SimpleNamespace(type="photo", file="a.jpg")

    result = handler(profile, item, Path("/tmp/run"))

    assert result == Path("/tmp/final.jpg")
    assert seen == [(profile, item, Path("/tmp/run"), Path("/tmp/app-data"))]


def test_make_assembly_handler_rejects_an_unknown_content_type() -> None:
    handler = postprocess.make_assembly_handler(Path("/tmp/app-data"))

    with pytest.raises(GeneratorError, match="тип контента"):
        handler(object(), SimpleNamespace(type="audio", file="a.mp3"), Path("/tmp/run"))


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


def test_write_text_result_writes_a_meta_sidecar_with_verdict_and_hashes(
    tmp_path: Path,
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    run_dir = _run_dir(tmp_path)
    verdict = _verdict(True, score=91)
    records: list[TextProvenance] = []

    result = postprocess.write_text_result(
        profile,
        _item(_source(tmp_path)),
        run_dir,
        _Writer(),
        lambda _: verdict,
        random.Random(1),
        settings=_settings(),
        record=records.append,
    )

    card_path = _text_path(run_dir)
    meta_path = card_path.with_name(f"{card_path.stem}.meta.json")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))

    assert result.path == card_path
    assert result.attempts == 1
    assert result.verdict is verdict
    assert json.loads(card_path.read_text(encoding="utf-8"))["blocks"]
    assert len(records) == 1
    assert meta["writer_model"] == "writer-model"
    assert meta["judge_model"] == "judge-model"
    assert meta["verdict_score"] == 91
    assert meta["verdict_scores"] == dict.fromkeys(CRITERIA, 10)
    assert meta["verdict_failed"] == []
    assert meta["attempts"] == 1
    assert meta["prompt_sha256"] == hashlib.sha256(text_prompt(profile).encode("utf-8")).hexdigest()
    assert meta["rubric_sha256"] == hashlib.sha256(rubric_text(profile).encode("utf-8")).hexdigest()
    assert meta["text_json"] == card_path.read_text(encoding="utf-8")


def test_write_text_result_without_jade_stores_null_judge_fields(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    records: list[TextProvenance] = []

    postprocess.write_text_result(
        profile,
        _item(_source(tmp_path)),
        _run_dir(tmp_path),
        _Writer(),
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
    )

    assert len(records) == 1
    provenance = records[0]
    assert provenance.judge_model is None
    assert provenance.rubric_sha256 is None
    assert provenance.verdict_score is None
    assert provenance.verdict_scores == {}
    assert provenance.verdict_reasons == {}
    assert provenance.verdict_failed == ()
    assert provenance.attempts == 1


def test_write_text_result_reuses_a_saved_card_without_recording(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    run_dir = _run_dir(tmp_path)
    path = _text_path(run_dir)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"blocks": [{"lines": ["Текст"]}]}), encoding="utf-8")
    records: list[TextProvenance] = []

    result = postprocess.write_text_result(
        profile,
        _item(_source(tmp_path)),
        run_dir,
        _ForbiddenWriter(),
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
    )

    assert result.path == path
    assert result.attempts == 0
    assert records == []
    assert not path.with_name(f"{path.stem}.meta.json").exists()


def test_sidecar_error_keeps_the_card_and_records_provenance(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    run_dir = _run_dir(tmp_path)
    meta_path = run_dir / "text" / f"{Path(_FILE).stem}.meta.json"
    meta_path.mkdir(parents=True)
    records: list[TextProvenance] = []

    result = postprocess.write_text_result(
        profile,
        _item(_source(tmp_path)),
        run_dir,
        _Writer(),
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
    )

    assert result.path.is_file()
    assert len(records) == 1


def test_prompt_and_rubric_hashes_follow_the_source_text(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    first: list[TextProvenance] = []
    second: list[TextProvenance] = []
    rubric_a = replace(profile, jade=JadeSettings(rubric="Первая рубрика"))
    rubric_b = replace(profile, jade=JadeSettings(rubric="Вторая рубрика"))

    postprocess.write_text_result(
        profile,
        _item(_source(tmp_path)),
        _run_dir(tmp_path),
        _Writer(),
        lambda _: _verdict(True),
        random.Random(1),
        settings=_settings(),
        record=first.append,
    )
    (profile.dir / "text_prompt.txt").write_text("Другой текст карточки.", encoding="utf-8")
    second_run = tmp_path / "generated" / "second"
    postprocess.write_text_result(
        profile,
        _item(_source(tmp_path)),
        second_run,
        _Writer(),
        lambda _: _verdict(True),
        random.Random(1),
        settings=_settings(),
        record=second.append,
    )

    assert first[0].prompt_sha256 != second[0].prompt_sha256

    rubrics: list[TextProvenance] = []
    for index, candidate in enumerate((rubric_a, rubric_b)):
        postprocess.write_text_result(
            candidate,
            _item(_source(tmp_path)),
            tmp_path / "generated" / f"rubric-{index}",
            _Writer(),
            lambda _: _verdict(True),
            random.Random(1),
            settings=_settings(),
            record=rubrics.append,
        )

    assert rubrics[0].rubric_sha256 != rubrics[1].rubric_sha256


def test_script_title_collision_sums_writer_calls_and_keeps_the_last_verdict(
    tmp_path: Path,
) -> None:
    make_profile(
        tmp_path / "profiles",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "script", "type": "video", "qa": ["clef"]}],
    )
    profile = load_profile("dating/profile_2", tmp_path / "profiles")
    run_dir = _run_dir(tmp_path)
    writer = _Writer(
        [
            "<result><block>ПЕРВЫЙ</block><block>раз</block></result>",
            "<result><block>ПЕРВЫЙ</block><block>два</block></result>",
            "<result><block>ВТОРОЙ</block><block>три</block></result>",
        ]
    )
    accepted = _verdict(True)
    first = replace(_item(None), producer="script")
    second = replace(_item(None), file=_FILE2, producer="script", look_id="c02")

    first_result = postprocess.write_text_result(
        profile,
        first,
        run_dir,
        writer,
        lambda _: accepted,
        random.Random(1),
        settings=_settings(),
    )
    second_result = postprocess.write_text_result(
        profile,
        second,
        run_dir,
        writer,
        lambda _: accepted,
        random.Random(1),
        settings=_settings(),
    )

    assert first_result.attempts == 1
    assert second_result.attempts == 2
    assert second_result.verdict is accepted
    assert second_result.overlay.blocks[0].lines == ("ВТОРОЙ",)


def test_write_text_asks_again_when_a_script_title_repeats(tmp_path: Path) -> None:
    make_profile(
        tmp_path / "profiles",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "script", "type": "video", "qa": ["clef"]}],
    )
    profile = load_profile("dating/profile_2", tmp_path / "profiles")
    run_dir = _run_dir(tmp_path)
    writer = _Writer(
        [
            "<result><block>ПЕРВЫЙ</block><block>раз</block></result>",
            "<result><block>ПЕРВЫЙ</block><block>два</block></result>",
            "<result><block>ВТОРОЙ</block><block>три</block></result>",
        ]
    )
    first = replace(_item(None), producer="script")
    second = replace(_item(None), file=_FILE2, producer="script", look_id="c02")

    postprocess.write_text(profile, first, run_dir, writer, None, random.Random(1))
    postprocess.write_text(profile, second, run_dir, writer, None, random.Random(1))

    assert writer.calls == 3
    titles = {
        json.loads(path.read_text(encoding="utf-8"))["blocks"][0]["lines"][0]
        for path in (run_dir / "text").glob("*.json")
    }
    assert titles == {"ПЕРВЫЙ", "ВТОРОЙ"}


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

    final = postprocess.assemble_video(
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

    published = postprocess.assemble_video(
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

    rebuilt = postprocess.assemble_video(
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
        postprocess.assemble_video(
            profile, _item(_source(tmp_path)), run_dir, random.Random(1), tmp_path
        )

    assert not (tmp_path / "content" / "dating" / "ru" / _FILE).exists()


def test_assemble_reports_a_missing_source(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")

    with pytest.raises(postprocess.MissingSource, match="исходник не найден"):
        postprocess.assemble_video(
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
        postprocess.assemble_video(
            profile, _item(source, frames=None), _run_dir(tmp_path), random.Random(1), tmp_path
        )

    with pytest.raises(GeneratorError, match="нет текста"):
        postprocess.assemble_video(
            profile, _item(source), _run_dir(tmp_path), random.Random(1), tmp_path
        )


def test_assemble_publishes_a_video_without_a_text_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "profiles"
    make_profile(
        root,
        pipeline=["generation", "assembly"],
        production=[{"producer": "vast", "type": "video", "qa": ["mp4"]}],
    )
    (root / "dating" / "profile_2" / "text_prompt.txt").unlink()
    profile = load_profile("dating/profile_2", root)
    source = _source(tmp_path)
    run_dir = _run_dir(tmp_path)
    audios: list[Path | None] = []
    mixed: list[tuple[Path, Path]] = []

    def mix_music(source: Path, output: Path, audio: Path | None) -> None:
        audios.append(audio)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"final")
        mixed.append((source, output))

    def forbidden(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError("a profile without text must not mix a card")

    def check(path: Path, expected: float, expect_audio: bool = False) -> SimpleNamespace:
        del expected, expect_audio
        return SimpleNamespace(duration=4.96, path=path)

    monkeypatch.setattr(postprocess.overlay, "mix_music", mix_music)
    monkeypatch.setattr(postprocess.overlay, "mix", forbidden)
    monkeypatch.setattr(postprocess.qa, "check_video", check)

    final = postprocess.assemble_video(profile, _item(source), run_dir, random.Random(1), tmp_path)

    assert final == run_dir / "final" / _FILE
    assert final.read_bytes() == b"final"
    assert mixed == [(source, final)]
    assert audios == [profile.audio_tracks[0]]
    assert not _text_path(run_dir).exists()
    assert (tmp_path / "content" / "dating" / "ru" / _FILE).read_bytes() == b"final"


def test_assemble_photo_publishes_the_pair_and_reuses_the_final(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = _photo_profile(tmp_path)
    run_dir = _run_dir(tmp_path)
    item = _photo_item(_photo_source(tmp_path))
    postprocess.write_text(profile, item, run_dir, _Writer(), None, random.Random(1))
    _patch_font(monkeypatch)

    final = postprocess.assemble_photo(profile, item, run_dir, tmp_path)

    assert final == run_dir / "final" / _PHOTO
    with Image.open(final) as image:
        assert image.format == "JPEG"
        assert image.size == (544, 960)
    sidecar = final.with_suffix(".json")
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {"text": "Текст карточки\nнапиши мне"}
    stock = tmp_path / "content" / "dating" / "ru"
    assert (stock / _PHOTO).read_bytes() == final.read_bytes()
    assert (stock / f"{Path(_PHOTO).stem}.json").read_text(encoding="utf-8") == (
        sidecar.read_text(encoding="utf-8")
    )

    def forbidden(*args: object, **kwargs: object) -> Image.Image:
        del args, kwargs
        raise AssertionError("a valid final photo must not be rendered again")

    monkeypatch.setattr(postprocess.overlay, "render_card", forbidden)

    assert postprocess.assemble_photo(profile, item, run_dir, tmp_path) == final


def test_assemble_photo_draws_the_profile_canvas_without_a_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = _photo_profile(tmp_path)
    run_dir = _run_dir(tmp_path)
    item = _photo_item(None)
    postprocess.write_text(profile, item, run_dir, _Writer(), None, random.Random(1))
    _patch_font(monkeypatch)

    final = postprocess.assemble_photo(profile, item, run_dir, tmp_path)

    with Image.open(final) as image:
        assert image.getpixel((0, 0)) == pytest.approx((255, 241, 220), abs=3)


def test_assemble_photo_reports_a_missing_recorded_source(tmp_path: Path) -> None:
    profile = _photo_profile(tmp_path)
    run_dir = _run_dir(tmp_path)
    item = _photo_item(tmp_path / "source" / "gone.jpg")
    postprocess.write_text(profile, item, run_dir, _Writer(), None, random.Random(1))

    with pytest.raises(postprocess.MissingSource, match="исходник не найден"):
        postprocess.assemble_photo(profile, item, run_dir, tmp_path)


@pytest.mark.parametrize("sidecar_state", ["missing", "other"])
def test_assemble_photo_redraws_a_final_when_the_pair_does_not_match_the_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sidecar_state: str
) -> None:
    profile = _photo_profile(tmp_path)
    run_dir = _run_dir(tmp_path)
    item = _photo_item(_photo_source(tmp_path))
    final = run_dir / "final" / _PHOTO
    final.parent.mkdir(parents=True)
    Image.new("RGB", (544, 960), "red").save(final, format="JPEG")
    old = final.read_bytes()
    if sidecar_state == "other":
        final.with_suffix(".json").write_text(
            json.dumps({"text": "Старый текст"}),
            encoding="utf-8",
        )
    _patch_font(monkeypatch)

    postprocess.write_text(profile, item, run_dir, _Writer(), None, random.Random(1))
    postprocess.assemble_photo(profile, item, run_dir, tmp_path)

    assert final.read_bytes() != old
    sidecar = final.with_suffix(".json")
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {"text": "Текст карточки\nнапиши мне"}
    stock = tmp_path / "content" / "dating" / "ru"
    assert (stock / _PHOTO).read_bytes() == final.read_bytes()
    assert (stock / f"{Path(_PHOTO).stem}.json").read_text(encoding="utf-8") == (
        sidecar.read_text(encoding="utf-8")
    )


def test_assemble_photo_requires_the_saved_text(tmp_path: Path) -> None:
    profile = _photo_profile(tmp_path)

    with pytest.raises(GeneratorError, match="нет текста"):
        postprocess.assemble_photo(profile, _photo_item(None), _run_dir(tmp_path), tmp_path)


def test_assemble_video_uses_the_video_layer_of_a_script_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(
        tmp_path / "profiles",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "script", "type": "video", "qa": ["mp4"]}],
    )
    profile = load_profile("dating/profile_2", tmp_path / "profiles")
    run_dir = _run_dir(tmp_path)
    item = _item(_source(tmp_path))
    postprocess.write_text(profile, item, run_dir, _Writer(), None, random.Random(1))
    _patch_media(monkeypatch, [])

    final = postprocess.assemble_video(profile, item, run_dir, random.Random(1), tmp_path)

    assert final == run_dir / "final" / _FILE
    assert final.read_bytes() == b"final"


def test_assemble_video_publishes_uniq_metadata_of_its_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    source = tmp_path / SOURCES_DIR / "ru" / "dating_profile_2" / "clip.mp4"
    source.parent.mkdir(parents=True)
    content = b"uniq-source"
    source.write_bytes(content)
    source_sha256 = hashlib.sha256(content).hexdigest()
    result = {
        "schema_version": 1,
        "status": "completed",
        "engine_version": "fake-1",
        "output_sha256": source_sha256,
        "qc": {"passed": True, "checks": {"frames": 12}},
        "seed": 42,
        "recipe_version": "recipe-1",
        "effects": [{"name": "grain", "opacity": 0.1}],
        "params": {"crf": 18},
        "timings_ms": {"render": 5},
    }
    result_doc = json.dumps(result)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        upsert_source(
            connection,
            SourceCandidate(
                path=source.relative_to(tmp_path).as_posix(),
                language="ru",
                profile_id=_PROFILE,
                sha256=source_sha256,
                size=len(content),
                duration=5.0,
            ),
            _NOW,
        )
        connection.commit()
        claim = uniq.claim_next(
            connection,
            language="ru",
            profile_id=_PROFILE,
            owner="test",
            now=datetime(2026, 1, 1, tzinfo=UTC),
            lease_seconds=3600,
            item=_FILE,
            run_id=_RUN_ID,
            attempt_root=tmp_path / "uniq" / _FILE,
        )
        assert claim is not None
        assert uniq.complete_claim(
            connection,
            claim,
            output_sha256=source_sha256,
            result_json=result_doc,
            published_path=source,
            published_result_path=source.with_name(f"{source.name}.uniq.json"),
            now=datetime(2026, 1, 1, tzinfo=UTC),
            lease_seconds=3600,
        )
        due = uniq_qc.claim_due(
            connection,
            owner="test-qc",
            now=datetime(2026, 1, 1, tzinfo=UTC),
            lease_seconds=3600,
            profiles=(_PROFILE,),
            limit=1,
        )
        assert len(due) == 1
        assert uniq_qc.pass_qc(
            connection,
            due[0],
            owner="test-qc",
            output_sha256=source_sha256,
            result_sha256=hashlib.sha256(result_doc.encode("utf-8")).hexdigest(),
            run_id=_RUN_ID,
            profile=_PROFILE,
            file=_FILE,
            source_path=str(source),
            release_status=DOWNLOADED,
            frames=12,
            now=datetime(2026, 1, 1, tzinfo=UTC),
        )
    finally:
        connection.close()

    item = replace(_item(source), producer="uniq")
    run_dir = _run_dir(tmp_path)
    postprocess.write_text(profile, item, run_dir, _Writer(), None, random.Random(1))
    _patch_media(monkeypatch, [])

    final = postprocess.assemble_video(profile, item, run_dir, random.Random(1), tmp_path)

    stored = load_uniqueization(
        tmp_path / DB_DIR / DB_FILENAME,
        [f"content/dating/ru/{_FILE}"],
    )
    assert final.read_bytes() == b"final"
    assert stored[f"content/dating/ru/{_FILE}"].copy_id == copy_id_for(
        _PROFILE,
        source_sha256,
        1,
        "fake-1",
        "recipe-1",
    )
    assert stored[f"content/dating/ru/{_FILE}"].copy_sha256 == hashlib.sha256(b"final").hexdigest()
    assert stored[f"content/dating/ru/{_FILE}"].seed == 42
    assert stored[f"content/dating/ru/{_FILE}"].effects == [{"name": "grain", "opacity": 0.1}]
    assert stored[f"content/dating/ru/{_FILE}"].qc == {"passed": True, "checks": {"frames": 12}}
