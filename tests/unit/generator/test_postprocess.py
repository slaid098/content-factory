"""Local text and assembly steps of one downloaded source."""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageFont
from tests.unit.generator.helpers import (
    fixture_profile,
    make_profile,
    resolve_text_profile_id,
    seed_text_profile,
)

from content_factory.constants import DB_DIR, DB_FILENAME, SOURCES_DIR
from content_factory.db import uniq, uniq_qc
from content_factory.db.connection import connect
from content_factory.db.generator_runs import DOWNLOADED, GeneratorItemRow
from content_factory.db.generator_texts import load_text, save_text
from content_factory.db.profile_text import (
    get_text_settings,
    list_topics,
    recent_titles,
    record_title,
    upsert_check,
    upsert_prompt,
)
from content_factory.db.sources import upsert_source
from content_factory.db.stock import load_uniqueization
from content_factory.exceptions.generator import (
    GeneratorError,
    ProfileError,
    QaError,
    TextError,
)
from content_factory.schemas.generator.checks import TextCheckVerdict
from content_factory.schemas.generator.text import (
    DEFAULT_USER_MESSAGE,
    TextProvenance,
)
from content_factory.schemas.generator.uniqueizer import SourceCandidate
from content_factory.schemas.profiles.checks import ProfileCheck
from content_factory.schemas.stock.uniqueization import copy_id_for
from content_factory.services.generator import load_profile, media, postprocess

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
        self.prompts: list[tuple[str, str]] = []

    def write(self, system_prompt: str, user_prompt: str = DEFAULT_USER_MESSAGE) -> str:
        self.calls += 1
        self.prompts.append((system_prompt, user_prompt))
        return self.answers[min(self.calls, len(self.answers)) - 1]


class _ForbiddenWriter:
    """Text model fake that fails when the saved card is ignored."""

    def write(self, system_prompt: str, user_prompt: str = DEFAULT_USER_MESSAGE) -> str:
        del system_prompt, user_prompt
        raise AssertionError("a saved text must be reused")


class _JudgeWriter:
    """Judge fake that pops queued answers and records its prompts."""

    def __init__(self, answers: list[str | Exception]) -> None:
        self.answers = list(answers)
        self.prompts: list[tuple[str, str]] = []

    def write(self, system_prompt: str, user_prompt: str = DEFAULT_USER_MESSAGE) -> str:
        self.prompts.append((system_prompt, user_prompt))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _judge_json(scores: dict[str, int], reasons: dict[str, str] | None = None) -> str:
    return json.dumps(
        {"scores": scores, "reasons": reasons or dict.fromkeys(scores, "ok")},
        ensure_ascii=False,
    )


def _check(
    check_id: str = "jade",
    *,
    prompt: str = "Рубрика Jade из БД.",
    criteria: tuple[str, ...] = ("hook",),
    floors: dict[str, int] | None = None,
    pass_score: int | None = 80,
    model: str | None = None,
    reasoning_effort: str | None = None,
    name: str | None = None,
) -> ProfileCheck:
    return ProfileCheck(
        id=check_id,
        kind="llm",
        enabled=True,
        stage="text",
        prompt=prompt,
        criteria=criteria,
        floors=floors or {},
        pass_score=pass_score,
        model=model,
        reasoning_effort=reasoning_effort,
        name=name,
    )


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        model="writer-model",
        judge_model="judge-model",
        reasoning_effort="low",
        judge_reasoning_effort="high",
    )


@contextmanager
def _db(tmp_path: Path) -> Iterator[object]:
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        yield connection
    finally:
        connection.close()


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


def _card(title: str, body: str = "напиши мне") -> str:
    return f"<result><block>{title}</block><block>{body}</block></result>"


def _seed_card(
    tmp_path: Path,
    profile_name: str = _PROFILE,
    *,
    cards: tuple[tuple[str, str], ...] = (("main", "Сгенерируй текст карточки."),),
    checks: tuple[ProfileCheck, ...] = (),
    topics: tuple[str, ...] = (),
    settings: dict[str, object] | None = None,
) -> str:
    return seed_text_profile(
        tmp_path,
        profile_name,
        cards=cards,
        checks=checks,
        topics=topics,
        settings=settings,
    )


def _text_write(
    profile: object,
    item: GeneratorItemRow,
    run_dir: Path,
    writer: object | None = None,
) -> Path:
    """Write a card with a seeded DB fixture for assembly tests."""
    data_dir = Path(profile.dir).parents[2]
    seed_text_profile(data_dir, profile.name)
    active = writer or _Writer()
    return postprocess.write_text(
        profile,  # type: ignore[arg-type]
        item,
        run_dir,
        active,  # type: ignore[arg-type]
        None,
        random.Random(1),
    )


def test_make_text_handler_reuses_a_saved_card_without_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    run_dir = _run_dir(tmp_path)
    path = _text_path(run_dir)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"blocks": [{"lines": ["Текст"]}]}), encoding="utf-8")
    monkeypatch.setattr(
        postprocess.texts,
        "TextClient",
        lambda *args, **kwargs: pytest.fail("no LLM call for a saved card"),
    )
    with _db(tmp_path) as connection:
        handler = postprocess.make_text_handler(_settings(), connection=connection)
        result = handler(profile, _item(None), run_dir)
    assert result is None
    assert path.read_text(encoding="utf-8") == json.dumps({"blocks": [{"lines": ["Текст"]}]})
    assert not (run_dir.parent / "text_rotation.json").exists()
    assert not list((run_dir / "text").glob("*.meta.json"))


def test_make_text_handler_uses_db_writer_settings_and_caches_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _seed_card(
        tmp_path,
        settings={
            "writer_model": "db-writer",
            "writer_reasoning_effort": "max",
            "topic_window": 50,
            "title_window": 50,
        },
    )
    calls: list[dict[str, object]] = []
    writer = _Writer([_card("Первый заголовок"), _card("Второй заголовок")])

    def factory(settings: object, **kwargs: object) -> _Writer:
        del settings
        calls.append(kwargs)
        return writer

    monkeypatch.setattr(postprocess.texts, "TextClient", factory)
    run_dir = _run_dir(tmp_path)
    with _db(tmp_path) as connection:
        handler = postprocess.make_text_handler(_settings(), connection=connection)
        handler(profile, _item(None), run_dir)
        second_item = replace(_item(None), file=_FILE2)
        handler(profile, second_item, run_dir)

    assert calls[0]["model"] == "db-writer"
    assert calls[0]["reasoning_effort"] == "max"
    assert "temperature" not in calls[0]
    assert len(calls) == 1


def test_make_text_handler_uses_separate_writer_and_judge_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    check = _check(model="jade-db", reasoning_effort="low")
    _seed_card(
        tmp_path,
        checks=(check,),
        settings={
            "writer_model": "db-writer",
            "writer_reasoning_effort": "max",
            "topic_window": 50,
            "title_window": 50,
        },
    )
    calls: list[dict[str, object]] = []
    writer = _Writer([_card("Заголовок")])
    judge = _JudgeWriter([_judge_json({"hook": 9})])

    def factory(settings: object, **kwargs: object) -> object:
        del settings
        calls.append(kwargs)
        if kwargs.get("temperature") == 0.0:
            return judge
        return writer

    monkeypatch.setattr(postprocess.texts, "TextClient", factory)
    records: list[TextProvenance] = []
    with _db(tmp_path) as connection:
        handler = postprocess.make_text_handler(
            _settings(),
            connection=connection,
            record=records.append,
        )
        handler(profile, _item(None), _run_dir(tmp_path))

    assert calls == [
        {"model": "db-writer", "reasoning_effort": "max"},
        {"model": "jade-db", "reasoning_effort": "low", "temperature": 0.0},
    ]
    assert len(records) == 1
    assert records[0].judge_model == "jade-db"
    assert records[0].writer_model == "db-writer"


def test_make_text_handler_records_provenance_once_and_reuses_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _seed_card(tmp_path)
    writer = _Writer([_card("Заголовок")])

    def factory(settings: object, **kwargs: object) -> _Writer:
        del settings, kwargs
        return writer

    monkeypatch.setattr(postprocess.texts, "TextClient", factory)
    records: list[TextProvenance] = []
    run_dir = _run_dir(tmp_path)
    with _db(tmp_path) as connection:
        handler = postprocess.make_text_handler(
            _settings(), connection=connection, record=records.append
        )
        handler(profile, _item(None), run_dir)
        handler(profile, _item(None), run_dir)

    assert len(records) == 1
    assert writer.calls == 1
    assert (run_dir / "text" / f"{Path(_FILE).stem}.meta.json").is_file()


@pytest.mark.parametrize("profile_text_model", [None, "profile-writer"])
def test_make_text_handler_falls_back_when_settings_row_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile_text_model: str | None,
) -> None:
    kwargs = {} if profile_text_model is None else {"extra": {"text_model": profile_text_model}}
    profile = fixture_profile(tmp_path / "profiles", **kwargs)
    _seed_card(tmp_path)
    calls: list[dict[str, object]] = []
    writer = _Writer([_card("Заголовок")])

    def factory(settings: object, **kwargs: object) -> _Writer:
        del settings
        calls.append(kwargs)
        return writer

    monkeypatch.setattr(postprocess.texts, "TextClient", factory)
    with _db(tmp_path) as connection:
        handler = postprocess.make_text_handler(_settings(), connection=connection)
        handler(profile, _item(None), _run_dir(tmp_path))
        text_settings = get_text_settings(connection, resolve_text_profile_id(tmp_path, _PROFILE))

    assert calls[0]["model"] == (profile_text_model or "writer-model")
    assert calls[0]["reasoning_effort"] == "low"
    assert (text_settings.topic_window, text_settings.title_window) == (50, 50)


def test_default_windows_limit_recent_titles_to_fifty(
    tmp_path: Path,
) -> None:
    _seed_card(tmp_path)
    profile_id = resolve_text_profile_id(tmp_path, _PROFILE)
    with _db(tmp_path) as connection:
        for index in range(51):
            record_title(
                connection,
                profile_id,
                f"Заголовок {index}",
                "import",
                now=f"2026-01-01T00:00:{index:02d}+00:00",
            )
        titles = recent_titles(connection, profile_id)
    assert len(titles) == 50
    assert titles[0] == "Заголовок 50"
    assert "Заголовок 0" not in titles


def test_write_text_without_db_cards_raises_profile_error(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")

    with pytest.raises(ProfileError, match="нет текстовых карточек"):
        postprocess.write_text_result(
            profile,
            _item(None),
            _run_dir(tmp_path),
            _Writer(),
            None,
            random.Random(1),
            settings=_settings(),
        )
    assert not _text_path(_run_dir(tmp_path)).exists()


def test_write_text_substitutes_topic_and_records_provenance(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    profile_id = _seed_card(
        tmp_path,
        cards=(("topic", "Тема: {{topic}}. Выбери {раз|два}."),),
        topics=("Тема первая", "Тема вторая"),
    )
    writer = _Writer([_card("Заголовок темы")])
    records: list[TextProvenance] = []

    result = postprocess.write_text_result(
        profile,
        _item(None),
        _run_dir(tmp_path),
        writer,
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
    )

    assert result.card_id == "topic"
    system_prompt, _ = writer.prompts[0]
    assert system_prompt.startswith("Тема: Тема первая. Выбери ")
    assert "{{topic}}" not in system_prompt
    assert records[0].topic_text == "Тема первая"
    assert records[0].topic_id is not None
    expected_prompt = "Тема: Тема первая. Выбери {раз|два}."
    assert records[0].prompt_sha256 == hashlib.sha256(expected_prompt.encode()).hexdigest()
    assert records[0].title == "Заголовок темы"
    assert records[0].prompt_card_id == "topic"
    assert records[0].prompt_version == 1
    with _db(tmp_path) as connection:
        topics = list_topics(connection, profile_id, active_only=False)
    assert [topic.use_count for topic in topics] == [1, 0]
    assert topics[0].last_used_at is not None


def test_write_text_without_topic_placeholder_does_not_pick_topic(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    profile_id = _seed_card(
        tmp_path,
        cards=(("main", "Пиши текст без темы."),),
        topics=("Лишняя тема",),
    )
    records: list[TextProvenance] = []

    postprocess.write_text_result(
        profile,
        _item(None),
        _run_dir(tmp_path),
        _Writer([_card("Заголовок")]),
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
    )

    assert records[0].topic_id is None
    assert records[0].topic_text is None
    with _db(tmp_path) as connection:
        topics = list_topics(connection, profile_id, active_only=False)
    assert topics[0].use_count == 0
    assert topics[0].last_used_at is None


def test_write_text_missing_topic_raises_profile_error(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _seed_card(tmp_path, cards=(("topic", "Тема: {{topic}}."),))

    with pytest.raises(ProfileError, match="нет активных тем"):
        postprocess.write_text_result(
            profile,
            _item(None),
            _run_dir(tmp_path),
            _Writer([_card("Заголовок")]),
            None,
            random.Random(1),
            settings=_settings(),
        )
    assert not _text_path(_run_dir(tmp_path)).exists()


def test_write_text_checks_feedback_rewrites_and_records_all_verdicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    jade = _check(
        prompt="Рубрика Jade из БД.",
        criteria=("hook",),
        floors={"hook": 6},
        model="jade-model",
        reasoning_effort="high",
    )
    logic = _check(
        "logic",
        prompt="Рубрика Logic из БД.",
        criteria=("logic",),
        floors={"logic": 6},
        model=None,
        reasoning_effort=None,
        name="Logic",
    )
    _seed_card(
        tmp_path,
        cards=(("main", "Тема: {{topic}}. Правила карточки."),),
        checks=(jade, logic),
        topics=("Тема про логику",),
    )
    writer = _Writer([_card("Первый вариант"), _card("Второй вариант")])
    judge = _JudgeWriter(
        [
            _judge_json({"hook": 5}, {"hook": "слабо"}),
            _judge_json({"logic": 4}, {"logic": "нет логики"}),
            _judge_json({"hook": 9}),
            _judge_json({"logic": 9}),
        ]
    )
    calls: list[tuple[str, str | None]] = []

    def judge_for(model: str, effort: str | None) -> _JudgeWriter:
        calls.append((model, effort))
        return judge

    monkeypatch.setattr(postprocess.texts.time, "sleep", lambda seconds: None)
    records: list[TextProvenance] = []
    result = postprocess.write_text_result(
        profile,
        _item(None),
        _run_dir(tmp_path),
        writer,
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
        judge_for=judge_for,
    )

    assert result.attempts == 2
    assert writer.calls == 2
    assert writer.prompts[1][1].startswith("Предыдущий текст отклонён гейтом")
    assert "hook" in writer.prompts[1][1]
    assert "logic" in writer.prompts[1][1]
    assert calls == [
        ("jade-model", "high"),
        ("judge-model", "high"),
        ("jade-model", "high"),
        ("judge-model", "high"),
    ]
    assert all("Тема про логику" in user for _, user in judge.prompts)
    provenance = records[0]
    assert isinstance(provenance.verdict_score, int)
    assert provenance.verdict_score == 90
    assert provenance.judge_model == "jade-model"
    assert provenance.rubric_sha256 == hashlib.sha256("Рубрика Jade из БД.".encode()).hexdigest()
    expected_prompt = "Тема: Тема про логику. Правила карточки."
    assert provenance.prompt_sha256 == hashlib.sha256(expected_prompt.encode()).hexdigest()
    assert provenance.attempts == 2
    assert provenance.title == "Второй вариант"
    assert provenance.topic_text == "Тема про логику"
    assert [entry["check_id"] for entry in provenance.check_results] == ["jade", "logic"]
    meta = json.loads(
        (_run_dir(tmp_path) / "text" / f"{Path(_FILE).stem}.meta.json").read_text(encoding="utf-8")
    )
    assert meta["check_results"][0]["check_id"] == "jade"
    assert meta["check_results"][0]["model"] == "jade-model"
    assert meta["check_results"][1]["model"] == "judge-model"
    assert meta["rubric_sha256"] == provenance.rubric_sha256
    assert meta["title"] == "Второй вариант"


def test_write_text_zero_checks_accepts_without_judge(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _seed_card(tmp_path, checks=())
    records: list[TextProvenance] = []

    result = postprocess.write_text_result(
        profile,
        _item(None),
        _run_dir(tmp_path),
        _Writer([_card("Заголовок")]),
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
        judge_for=lambda model, effort: pytest.fail("no judge expected"),
    )

    assert isinstance(result.verdict, type(None))
    assert result.attempts == 1
    assert records[0].judge_model is None
    assert records[0].rubric_sha256 is None
    assert records[0].check_results == ()
    assert records[0].verdict_score is None


def test_write_text_all_disabled_checks_accept_without_judge(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _seed_card(tmp_path, checks=(replace(_check(), enabled=False),))
    records: list[TextProvenance] = []

    result = postprocess.write_text_result(
        profile,
        _item(None),
        _run_dir(tmp_path),
        _Writer([_card("Заголовок")]),
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
        judge_for=lambda model, effort: pytest.fail("no judge expected"),
    )

    assert result.attempts == 1
    assert result.verdict is None
    assert _text_path(_run_dir(tmp_path)).is_file()
    assert records[0].attempts == 1
    assert records[0].judge_model is None
    assert records[0].rubric_sha256 is None
    assert records[0].check_results == ()


def test_write_text_ignores_legacy_gate_and_empty_checks_accept(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _seed_card(tmp_path, checks=())

    def gate(overlay: object) -> object:
        del overlay
        raise AssertionError("legacy gate must not run on DB checks")

    postprocess.write_text_result(
        profile,
        _item(None),
        _run_dir(tmp_path),
        _Writer([_card("Заголовок")]),
        gate,  # type: ignore[arg-type]
        random.Random(1),
        settings=_settings(),
    )
    assert _text_path(_run_dir(tmp_path)).is_file()


def test_write_text_judge_error_is_feedback_and_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _seed_card(tmp_path, checks=(_check(),))
    writer = _Writer([_card("Первый"), _card("Второй")])
    judge = _JudgeWriter([TextError("судья лёг"), _judge_json({"hook": 9})])
    monkeypatch.setattr(postprocess.texts.time, "sleep", lambda seconds: None)
    records: list[TextProvenance] = []

    result = postprocess.write_text_result(
        profile,
        _item(None),
        _run_dir(tmp_path),
        writer,
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
        judge_for=lambda model, effort: judge,
    )

    assert result.attempts == 2
    assert writer.prompts[1][1].startswith("судья недоступен:")
    assert "судья лёг" in writer.prompts[1][1]
    assert records[0].attempts == 2
    assert len(records[0].check_results) == 1


def test_write_text_second_check_judge_error_is_feedback_and_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _seed_card(
        tmp_path,
        checks=(
            _check("jade", criteria=("hook",)),
            _check("logic", criteria=("logic",), name="Logic"),
        ),
    )
    writer = _Writer([_card("Первый"), _card("Второй")])
    judge = _JudgeWriter(
        [
            _judge_json({"hook": 9}),
            TextError("вторая проверка лёг"),
            _judge_json({"hook": 9}),
            _judge_json({"logic": 9}),
        ]
    )
    monkeypatch.setattr(postprocess.texts.time, "sleep", lambda seconds: None)
    records: list[TextProvenance] = []

    result = postprocess.write_text_result(
        profile,
        _item(None),
        _run_dir(tmp_path),
        writer,
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
        judge_for=lambda model, effort: judge,
    )

    assert result.attempts == 2
    assert writer.prompts[1][1].startswith("судья недоступен:")
    assert "вторая проверка лёг" in writer.prompts[1][1]
    assert records[0].attempts == 2
    assert [entry["check_id"] for entry in records[0].check_results] == ["jade", "logic"]


def test_write_text_four_check_failures_raise_and_do_not_touch_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    profile_id = _seed_card(tmp_path, checks=(_check(),))
    writer = _Writer([_card(f"Вариант {index}") for index in range(4)])
    failing = _judge_json({"hook": 1}, {"hook": "слабо"})
    judge = _JudgeWriter([failing] * 4)
    monkeypatch.setattr(postprocess.texts.time, "sleep", lambda seconds: None)
    run_dir = _run_dir(tmp_path)

    with pytest.raises(TextError, match="jade 10/100"):
        postprocess.write_text_result(
            profile,
            _item(None),
            run_dir,
            writer,
            None,
            random.Random(1),
            settings=_settings(),
            judge_for=lambda model, effort: judge,
        )

    assert writer.calls == 4
    assert not _text_path(run_dir).exists()
    assert not (run_dir.parent / "text_rotation.json").exists()
    with _db(tmp_path) as connection:
        titles = recent_titles(connection, profile_id)
        assert titles == []
        assert load_text(connection, _RUN_ID, _PROFILE, _FILE) is None


def test_title_anti_repeat_checks_db_and_current_run(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    profile_id = _seed_card(tmp_path)
    with _db(tmp_path) as connection:
        record_title(connection, profile_id, "Старый заголовок", "import")
    writer = _Writer(
        [
            _card("Старый заголовок"),
            _card("Заголовок один"),
            _card("Заголовок один"),
            _card("Заголовок два"),
        ]
    )
    run_dir = _run_dir(tmp_path)
    records: list[TextProvenance] = []
    first = postprocess.write_text_result(
        profile,
        _item(None),
        run_dir,
        writer,
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
    )
    second_item = replace(_item(None), file=_FILE2)
    second = postprocess.write_text_result(
        profile,
        second_item,
        run_dir,
        writer,
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
    )

    assert first.card_id == "main"
    assert first.overlay.blocks[0].lines == ("Заголовок один",)
    assert first.attempts == 2
    assert second.overlay.blocks[0].lines == ("Заголовок два",)
    assert second.attempts == 2
    assert [record.title for record in records] == ["Заголовок один", "Заголовок два"]
    with _db(tmp_path) as connection:
        titles = recent_titles(connection, profile_id)
    assert titles == ["Заголовок два", "Заголовок один", "Старый заголовок"]


def test_title_anti_repeat_exhaustion_raises_and_saves_nothing(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    profile_id = _seed_card(tmp_path)
    with _db(tmp_path) as connection:
        record_title(connection, profile_id, "Повтор", "import")
    writer = _Writer([_card("Повтор")] * 3)
    run_dir = _run_dir(tmp_path)

    with pytest.raises(TextError, match="повторяется после 3 попыток"):
        postprocess.write_text_result(
            profile,
            _item(None),
            run_dir,
            writer,
            None,
            random.Random(1),
            settings=_settings(),
        )

    assert writer.calls == 3
    assert not _text_path(run_dir).exists()
    assert not (run_dir.parent / "text_rotation.json").exists()
    with _db(tmp_path) as connection:
        assert recent_titles(connection, profile_id) == ["Повтор"]
        assert load_text(connection, _RUN_ID, _PROFILE, _FILE) is None


def test_title_anti_repeat_sums_attempts_across_check_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    profile_id = _seed_card(tmp_path, checks=(_check(),))
    with _db(tmp_path) as connection:
        record_title(connection, profile_id, "Повтор", "import")
    writer = _Writer([_card("Вариант"), _card("Повтор"), _card("Новый")])
    judge = _JudgeWriter(
        [
            _judge_json({"hook": 1}, {"hook": "слабо"}),
            _judge_json({"hook": 9}),
            _judge_json({"hook": 9}),
        ]
    )
    monkeypatch.setattr(postprocess.texts.time, "sleep", lambda seconds: None)
    records: list[TextProvenance] = []

    postprocess.write_text_result(
        profile,
        _item(None),
        _run_dir(tmp_path),
        writer,
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
        judge_for=lambda model, effort: judge,
    )

    assert writer.calls == 3
    assert records[0].attempts == 3
    assert records[0].title == "Новый"


def test_inextractable_title_skips_anti_repeat(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    profile_id = _seed_card(tmp_path)
    records: list[TextProvenance] = []

    result = postprocess.write_text_result(
        profile,
        _item(None),
        _run_dir(tmp_path),
        _Writer([_card("!!!!!!")]),
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
    )

    assert result.overlay.blocks[0].lines == ("!!!!!!",)
    assert records[0].title == "!!!!!!"
    with _db(tmp_path) as connection:
        assert recent_titles(connection, profile_id) == []


def test_write_text_provenance_uses_latest_prompt_version_and_db_rubric(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    profile_id = _seed_card(tmp_path, checks=(_check(prompt="Первый вариант рубрики."),))
    with _db(tmp_path) as connection:
        upsert_prompt(
            connection,
            profile_id,
            "text",
            "main",
            "Обновлённый текст карточки.",
            position=0,
        )
        upsert_prompt(
            connection,
            profile_id,
            "text",
            "main",
            "Обновлённый текст карточки.",
            position=0,
        )
        upsert_check(
            connection,
            profile_id,
            _check(prompt="Второй вариант рубрики."),
            position=0,
        )
    records: list[TextProvenance] = []
    judge = _JudgeWriter([_judge_json({"hook": 9})])

    postprocess.write_text_result(
        profile,
        _item(None),
        _run_dir(tmp_path),
        _Writer([_card("Заголовок")]),
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
        judge_for=lambda model, effort: judge,
    )

    assert records[0].prompt_version == 2
    assert (
        records[0].prompt_sha256
        == hashlib.sha256("Обновлённый текст карточки.".encode()).hexdigest()
    )
    assert (
        records[0].rubric_sha256 == hashlib.sha256("Второй вариант рубрики.".encode()).hexdigest()
    )


def test_write_text_raises_when_the_model_keeps_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Broken:
        def write(self, system_prompt: str, user_prompt: str = DEFAULT_USER_MESSAGE) -> str:
            del system_prompt, user_prompt
            raise TextError("модель недоступна")

    profile = fixture_profile(tmp_path / "profiles")
    _seed_card(tmp_path)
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


def test_write_text_saves_the_card_from_the_database(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _seed_card(tmp_path)
    writer = _Writer()

    path = postprocess.write_text(
        profile, _item(_source(tmp_path)), _run_dir(tmp_path), writer, None, random.Random(1)
    )

    assert path == _text_path(_run_dir(tmp_path))
    assert path.is_file()
    assert writer.calls == 1
    assert writer.prompts[0][0] == "Сгенерируй текст карточки."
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


@pytest.mark.parametrize("card_state", ["missing", "broken"])
def test_write_text_result_keeps_sidecar_when_db_row_exists(
    tmp_path: Path, card_state: str
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _seed_card(tmp_path)
    run_dir = _run_dir(tmp_path)
    meta_path = run_dir / "text" / f"{Path(_FILE).stem}.meta.json"
    records: list[TextProvenance] = []

    postprocess.write_text_result(
        profile,
        _item(None),
        run_dir,
        _Writer([_card("Первый")]),
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
    )
    with _db(tmp_path) as connection:
        save_text(connection, records[0])
    original_meta = meta_path.read_text(encoding="utf-8")

    card_path = _text_path(run_dir)
    if card_state == "missing":
        card_path.unlink()
    else:
        card_path.write_text("{broken", encoding="utf-8")
    records.clear()
    result = postprocess.write_text_result(
        profile,
        _item(None),
        run_dir,
        _Writer([_card("Второй")]),
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
    )

    assert result.overlay.blocks[0].lines == ("Второй",)
    assert records == []
    assert meta_path.read_text(encoding="utf-8") == original_meta
    with _db(tmp_path) as connection:
        stored = load_text(connection, _RUN_ID, _PROFILE, _FILE)
    assert stored is not None and stored.title == "Первый"


def test_sidecar_error_keeps_the_card_and_records_provenance(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _seed_card(tmp_path)
    run_dir = _run_dir(tmp_path)
    meta_path = run_dir / "text" / f"{Path(_FILE).stem}.meta.json"
    meta_path.mkdir(parents=True)
    records: list[TextProvenance] = []

    result = postprocess.write_text_result(
        profile,
        _item(_source(tmp_path)),
        run_dir,
        _Writer([_card("Заголовок")]),
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
    )

    assert result.path.is_file()
    assert len(records) == 1


def test_write_text_result_sidecar_has_new_provenance_fields(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _seed_card(
        tmp_path,
        cards=(("topic", "Тема: {{topic}}."),),
        topics=("Тема",),
        checks=(_check(),),
    )
    judge = _JudgeWriter([_judge_json({"hook": 9})])
    records: list[TextProvenance] = []

    result = postprocess.write_text_result(
        profile,
        _item(_source(tmp_path)),
        _run_dir(tmp_path),
        _Writer([_card("Заголовок")]),
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
        judge_for=lambda model, effort: judge,
    )

    meta = json.loads(
        (_run_dir(tmp_path) / "text" / f"{Path(_FILE).stem}.meta.json").read_text(encoding="utf-8")
    )
    assert result.verdict is not None
    assert isinstance(result.verdict, TextCheckVerdict)
    assert meta == json.loads(json.dumps(asdict(records[0]), ensure_ascii=False))
    assert meta["title"] == "Заголовок"
    assert meta["topic_text"] == "Тема"
    assert meta["topic_id"] is not None
    assert meta["prompt_card_id"] == "topic"
    assert meta["prompt_version"] == 1
    assert meta["check_results"][0]["check_id"] == "jade"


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


def test_assemble_mixes_checks_and_publishes(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    run_dir = _run_dir(tmp_path)
    _text_write(profile, _item(_source(tmp_path)), run_dir)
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
    _text_write(profile, _item(_source(tmp_path)), run_dir)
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
    _text_write(profile, _item(_source(tmp_path)), run_dir)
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
    _text_write(profile, _item(_source(tmp_path)), run_dir)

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
    _text_write(profile, item, run_dir)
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
    _text_write(profile, item, run_dir)
    _patch_font(monkeypatch)

    final = postprocess.assemble_photo(profile, item, run_dir, tmp_path)

    with Image.open(final) as image:
        assert image.getpixel((0, 0)) == pytest.approx((255, 241, 220), abs=3)


def test_assemble_photo_reports_a_missing_recorded_source(tmp_path: Path) -> None:
    profile = _photo_profile(tmp_path)
    run_dir = _run_dir(tmp_path)
    item = _photo_item(tmp_path / "source" / "gone.jpg")
    _text_write(profile, item, run_dir)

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

    _text_write(profile, item, run_dir)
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
    _text_write(profile, item, run_dir)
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
    _text_write(profile, item, run_dir)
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
