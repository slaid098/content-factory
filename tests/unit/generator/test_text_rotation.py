"""Text card rotation: success advances, failure/repeat keep the cursor."""

from __future__ import annotations

import hashlib
import json
import random
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.unit.generator.helpers import (
    make_profile,
    resolve_text_profile_id,
    seed_text_profile,
)

from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR
from content_factory.db.connection import connect
from content_factory.db.profile_text import upsert_prompt
from content_factory.exceptions.generator import TextError
from content_factory.schemas.generator.text import DEFAULT_USER_MESSAGE
from content_factory.schemas.profiles.checks import ProfileCheck
from content_factory.services.generator import postprocess, rotation
from content_factory.services.generator.profiles import load_profile

_RUN_ID = "20260101T000000Z"
_FILE = f"dating_profile_2_{_RUN_ID}_001.mp4"
_FILE2 = f"dating_profile_2_{_RUN_ID}_002.mp4"
_FILE3 = f"dating_profile_2_{_RUN_ID}_003.mp4"


class _RecordingWriter:
    """Writer fake that records system prompts and returns cards."""

    def __init__(self, answer: str | None = None) -> None:
        self.answer = answer
        self.prompts: list[str] = []
        self.calls = 0

    def write(self, system_prompt: str, user_prompt: str = DEFAULT_USER_MESSAGE) -> str:
        del user_prompt
        self.calls += 1
        self.prompts.append(system_prompt)
        if self.answer is not None:
            return self.answer
        return f"<result><block>Текст карточки {self.calls}</block></result>"


class _FailingWriter:
    """Writer fake that fails every call."""

    def __init__(self) -> None:
        self.calls = 0

    def write(self, system_prompt: str, user_prompt: str = DEFAULT_USER_MESSAGE) -> str:
        del system_prompt, user_prompt
        self.calls += 1
        raise TextError("модель недоступна")


class _JudgeWriter:
    """Judge fake that records messages and returns a passing verdict."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def write(self, system_prompt: str, user_prompt: str = DEFAULT_USER_MESSAGE) -> str:
        del system_prompt
        self.prompts.append(user_prompt)
        scores = dict.fromkeys(
            ("hook", "scene", "punch", "voice", "audience", "variety", "format"), 9
        )
        return json.dumps(
            {"scores": scores, "reasons": dict.fromkeys(scores, "ok")},
            ensure_ascii=False,
        )


_CARDS = (
    ("first", "Пиши первый вариант."),
    ("second", "Пиши второй вариант."),
)


def _profile(tmp_path: Path):
    directory = make_profile(tmp_path / PROFILES_DIR)
    seed_text_profile(
        tmp_path,
        "dating/profile_2",
        cards=_CARDS,
        settings={
            "writer_model": None,
            "writer_reasoning_effort": None,
            "topic_window": 50,
            "title_window": 50,
        },
    )
    return load_profile("dating/profile_2", tmp_path / PROFILES_DIR), directory


def _run_dir(tmp_path: Path, run_id: str = _RUN_ID) -> Path:
    path = tmp_path / "generated" / "ru" / "dating_profile_2" / run_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _item(file: str = _FILE):
    return SimpleNamespace(
        run_id=_RUN_ID,
        profile="dating/profile_2",
        file=file,
        producer="vast",
        look_id="c01",
    )


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        model="writer-model",
        judge_model="judge-model",
        reasoning_effort="none",
        judge_reasoning_effort="high",
    )


def _cursor(run_dir: Path) -> dict[str, object]:
    return json.loads(
        (run_dir.parent / rotation.TEXT_ROTATION_FILENAME).read_text(encoding="utf-8")
    )


def test_text_cards_rotate_round_robin_after_each_success(tmp_path: Path) -> None:
    profile, _ = _profile(tmp_path)
    run_dir = _run_dir(tmp_path)
    writer = _RecordingWriter()

    first = postprocess.write_text_result(
        profile, _item(_FILE), run_dir, writer, None, random.Random(1)
    )
    assert _cursor(run_dir)["next_card_id"] == "second"
    assert _cursor(run_dir)["last_card_id"] == "first"

    second = postprocess.write_text_result(
        profile, _item(_FILE2), run_dir, writer, None, random.Random(1)
    )
    assert _cursor(run_dir)["next_card_id"] == "first"

    third = postprocess.write_text_result(
        profile, _item(_FILE3), run_dir, writer, None, random.Random(1)
    )

    assert [first.card_id, second.card_id, third.card_id] == ["first", "second", "first"]
    assert writer.prompts == [
        "Пиши первый вариант.",
        "Пиши второй вариант.",
        "Пиши первый вариант.",
    ]


def test_failed_generation_keeps_the_text_cursor(tmp_path: Path) -> None:
    profile, _ = _profile(tmp_path)
    run_dir = _run_dir(tmp_path)
    writer = _RecordingWriter()
    postprocess.write_text_result(profile, _item(_FILE), run_dir, writer, None, random.Random(1))
    before = (run_dir.parent / rotation.TEXT_ROTATION_FILENAME).read_bytes()

    failing = _FailingWriter()
    with pytest.raises(TextError, match="модель недоступна"):
        postprocess.write_text_result(
            profile, _item(_FILE2), run_dir, failing, None, random.Random(1)
        )

    assert (run_dir.parent / rotation.TEXT_ROTATION_FILENAME).read_bytes() == before
    assert not (run_dir / "text" / f"{Path(_FILE2).stem}.json").exists()
    retry = postprocess.write_text_result(
        profile, _item(_FILE2), run_dir, writer, None, random.Random(1)
    )
    assert retry.card_id == "second"
    assert writer.prompts[-1] == "Пиши второй вариант."


def test_repeated_item_reuses_saved_card_and_does_not_advance_cursor(tmp_path: Path) -> None:
    profile, _ = _profile(tmp_path)
    run_dir = _run_dir(tmp_path)
    writer = _RecordingWriter()
    first = postprocess.write_text_result(
        profile, _item(_FILE), run_dir, writer, None, random.Random(1)
    )
    cursor_before = (run_dir.parent / rotation.TEXT_ROTATION_FILENAME).read_bytes()

    repeated = postprocess.write_text_result(
        profile, _item(_FILE), run_dir, _FailingWriter(), None, random.Random(1)
    )

    assert repeated.attempts == 0
    assert repeated.card_id is None
    assert first.card_id == "first"
    assert (run_dir.parent / rotation.TEXT_ROTATION_FILENAME).read_bytes() == cursor_before
    assert _cursor(run_dir)["next_card_id"] == "second"


def test_card_edit_normalizes_the_stale_text_cursor(tmp_path: Path) -> None:
    profile, _ = _profile(tmp_path)
    run_dir = _run_dir(tmp_path)
    writer = _RecordingWriter()
    postprocess.write_text_result(profile, _item(_FILE), run_dir, writer, None, random.Random(1))
    assert _cursor(run_dir)["next_card_id"] == "second"

    db_id = resolve_text_profile_id(tmp_path, "dating/profile_2")
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        upsert_prompt(connection, db_id, "text", "second", "Пиши второй.", enabled=False)
        upsert_prompt(connection, db_id, "text", "third", "Пиши третий вариант.", position=1)
    finally:
        connection.close()

    result = postprocess.write_text_result(
        profile, _item(_FILE2), run_dir, writer, None, random.Random(1)
    )

    assert result.card_id == "third"
    assert writer.prompts[-1] == "Пиши третий вариант."
    assert _cursor(run_dir)["next_card_id"] == "first"


def test_selected_text_card_reaches_judge_and_provenance(tmp_path: Path) -> None:
    directory = make_profile(tmp_path / PROFILES_DIR)
    check = ProfileCheck(
        id="jade",
        kind="llm",
        enabled=True,
        stage="text",
        prompt="Рубрика Jade из БД.",
        criteria=("hook",),
        floors={"hook": 6},
        pass_score=80,
        model="jade-model",
        reasoning_effort="high",
    )
    seed_text_profile(
        tmp_path,
        "dating/profile_2",
        cards=(
            ("first", "Правила первого варианта."),
            ("second", "Правила второго варианта."),
        ),
        checks=(check,),
    )
    del directory
    profile = load_profile("dating/profile_2", tmp_path / PROFILES_DIR)
    run_dir = _run_dir(tmp_path)
    writer = _RecordingWriter()
    records: list[object] = []
    judge = _JudgeWriter()

    postprocess.write_text_result(
        profile,
        _item(_FILE),
        run_dir,
        writer,
        None,
        random.Random(1),
        settings=_settings(),
        judge_for=lambda model, effort: judge,
    )
    calls: list[tuple[str, str | None]] = []

    def judge_for(model: str, effort: str | None) -> _JudgeWriter:
        calls.append((model, effort))
        return judge

    second = postprocess.write_text_result(
        profile,
        _item(_FILE2),
        run_dir,
        writer,
        None,
        random.Random(1),
        settings=_settings(),
        record=records.append,
        judge_for=judge_for,
    )

    meta = json.loads(
        (run_dir / "text" / f"{Path(_FILE2).stem}.meta.json").read_text(encoding="utf-8")
    )
    assert second.card_id == "second"
    assert calls == [("jade-model", "high")]
    assert "Правила второго варианта." in judge.prompts[-1]
    assert "Правила первого варианта." not in judge.prompts[-1]
    assert meta["prompt_sha256"] == hashlib.sha256("Правила второго варианта.".encode()).hexdigest()
    assert meta["rubric_sha256"] == hashlib.sha256("Рубрика Jade из БД.".encode()).hexdigest()
    assert meta["prompt_card_id"] == "second"
    assert meta["prompt_version"] == 1
    assert len(records) == 1


def test_text_rotation_keeps_existing_video_rotation_file_intact(tmp_path: Path) -> None:
    profile, _ = _profile(tmp_path)
    run_dir = _run_dir(tmp_path)
    video_cursor = run_dir.parent / "rotation.json"
    original = json.dumps(
        {
            "last_look_id": "c02",
            "run_id": "video-run",
            "updated_at": "2026-01-01T00:00:00+00:00",
        },
        indent=2,
    )
    video_cursor.write_text(original + "\n", encoding="utf-8")

    postprocess.write_text_result(
        profile, _item(_FILE), run_dir, _RecordingWriter(), None, random.Random(1)
    )

    assert video_cursor.read_text(encoding="utf-8") == original + "\n"
    assert (run_dir.parent / rotation.TEXT_ROTATION_FILENAME).is_file()
    assert load_profile("dating/profile_2", tmp_path / PROFILES_DIR).name == profile.name


def test_text_cursor_helpers_handle_missing_broken_and_empty_states(tmp_path: Path) -> None:
    path = tmp_path / "generated" / "ru" / "dating_profile_2" / "text_rotation.json"
    assert rotation.read_text_cursor_state(path) is None
    assert rotation.resolve_text_card_id(["a", "b"], None) == "a"
    assert rotation.resolve_text_card_id([], None) is None

    path.parent.mkdir(parents=True)
    path.write_text("{", encoding="utf-8")
    assert rotation.read_text_cursor_state(path) is None
    path.write_text(json.dumps({"next_card_id": 42}), encoding="utf-8")
    assert rotation.read_text_cursor_state(path) is None

    next_id = rotation.advance_text_cursor(
        path,
        card_ids=["a", "b", "c"],
        card_id="c",
        run_id="run-1",
    )
    assert next_id == "a"
    assert rotation.read_text_cursor_state(path) == ("a", "c")
    assert not list(path.parent.glob(".*.tmp"))


def test_parallel_text_cursor_updates_stay_valid(tmp_path: Path) -> None:
    path = tmp_path / "generated" / "ru" / "dating_profile_2" / "text_rotation.json"
    card_ids = ["a", "b", "c"]

    def advance(index: int) -> None:
        rotation.advance_text_cursor(
            path,
            card_ids=card_ids,
            card_id=card_ids[index % len(card_ids)],
            run_id=f"run-{index}",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(advance, range(24)))

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["next_card_id"] in card_ids
    assert payload["last_card_id"] in card_ids
    state = rotation.read_text_cursor_state(path)
    assert state is not None
    assert state[0] in card_ids
    assert state[1] in card_ids
    assert not list(path.parent.glob(".*.tmp"))


def test_posts_profile_uses_the_same_text_rotation(tmp_path: Path) -> None:
    directory = make_profile(
        tmp_path / PROFILES_DIR,
        "dating/posts_1",
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo", "qa": ["image"]}],
        width=1080,
        height=1350,
        audio=False,
    )
    (directory / "looks.yaml").unlink()
    (directory / "prompt_template.txt").unlink()
    seed_text_profile(
        tmp_path,
        "dating/posts_1",
        cards=(
            ("post_a", "Текст первого поста."),
            ("post_b", "Текст второго поста."),
        ),
    )
    profile = load_profile("dating/posts_1", tmp_path / PROFILES_DIR)
    run_dir = tmp_path / "generated" / "ru" / "dating_posts_1" / _RUN_ID
    run_dir.mkdir(parents=True)
    writer = _RecordingWriter("<result><block>Текст поста</block><block>подпись</block></result>")
    item = SimpleNamespace(
        run_id=_RUN_ID,
        profile="dating/posts_1",
        file="posts_1.jpg",
        producer="card",
        look_id=None,
    )

    result = postprocess.write_text_result(profile, item, run_dir, writer, None, random.Random(1))

    assert result.card_id == "post_a"
    assert writer.prompts == ["Текст первого поста."]
    assert (
        json.loads((run_dir.parent / rotation.TEXT_ROTATION_FILENAME).read_text(encoding="utf-8"))[
            "next_card_id"
        ]
        == "post_b"
    )
