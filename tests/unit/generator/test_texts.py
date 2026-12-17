"""Text step: markup parsing, retries and the saved card JSON."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest
from tests.unit.generator.helpers import fixture_profile

from content_factory.exceptions.generator import ProfileError, TextError
from content_factory.schemas.generator.jade import CRITERIA, JadeVerdict
from content_factory.schemas.profiles.checks import ProfileCheck
from content_factory.services.generator.texts import (
    TextOutcome,
    _Overlay,
    _TextBlock,
    generate_outcome,
    generate_overlay,
    parse_overlays,
    save_overlay,
)


class _Writer:
    def __init__(self, answers: list[str | Exception]) -> None:
        self.answers = answers
        self.calls = 0

    def write(self, system_prompt: str) -> str:
        del system_prompt
        self.calls += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_two_results_with_two_blocks_are_parsed() -> None:
    raw = (
        "<result>\n<block>Первая строка\nВторая строка</block>\n"
        "<block>напиши мне</block>\n</result>\n"
        "<result><block>Другой текст</block><block>женись на мне</block></result>"
    )

    overlays = parse_overlays(raw)

    assert len(overlays) == 2
    assert overlays[0].blocks[0].lines == ("Первая строка", "Вторая строка")
    assert overlays[0].blocks[1].lines == ("напиши мне",)
    assert overlays[1].blocks[0].lines == ("Другой текст",)


def test_single_block_and_plain_answer_are_accepted() -> None:
    single = parse_overlays("<result><block>Только один блок</block></result>")
    plain = parse_overlays("Просто текст без тегов")

    assert single[0].blocks == (_TextBlock(lines=("Только один блок",)),)
    assert plain[0].blocks == (_TextBlock(lines=("Просто текст без тегов",)),)


def test_empty_and_short_answers_are_rejected() -> None:
    assert parse_overlays("") == ()
    assert parse_overlays("<result><block>абв</block></result>") == ()


def test_retry_returns_the_first_parsed_answer(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _Writer([TextError("нет сети"), "<result><block>Текст карточки</block></result>"])
    pauses: list[float] = []

    overlay = generate_overlay(profile, writer, attempts=2, pause=0.5, sleep=pauses.append)

    assert writer.calls == 2
    assert pauses == [0.5]
    assert overlay.blocks[0].lines == ("Текст карточки",)


def test_all_attempts_failing_raise_text_error(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _Writer([TextError("нет сети"), "аб", TextError("снова нет сети")])

    with pytest.raises(TextError, match="не получен"):
        generate_overlay(profile, writer, attempts=3, pause=0, sleep=lambda _: None)


class _FeedbackWriter:
    """Writer port that records the feedback of every call."""

    def __init__(self, answers: list[str]) -> None:
        self.answers = answers
        self.user_prompts: list[str] = []

    def write(self, system_prompt: str, user_prompt: str = "") -> str:
        del system_prompt
        self.user_prompts.append(user_prompt)
        return self.answers.pop(0)


def _verdict(score: int, failed: tuple[str, ...]) -> JadeVerdict:
    return JadeVerdict(
        score=score,
        scores=dict.fromkeys(CRITERIA, 9 if not failed else 5),
        reasons={"hook": "нет крючка"},
        failed=failed,
    )


def test_gate_rejection_is_rewritten_with_feedback(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _FeedbackWriter(
        [
            "<result><block>Первый вариант</block></result>",
            "<result><block>Второй вариант</block></result>",
        ]
    )
    verdicts = [_verdict(70, ("total",)), _verdict(88, ())]

    overlay = generate_overlay(
        profile,
        writer,
        gate=lambda _: verdicts.pop(0),
        attempts=2,
        pause=0,
        sleep=lambda _: None,
    )

    assert overlay.blocks[0].lines == ("Второй вариант",)
    assert writer.user_prompts[0] == ""
    assert "Jade" in writer.user_prompts[1]
    assert "нет крючка" in writer.user_prompts[1]


def test_generate_outcome_returns_the_accepted_verdict_and_writer_calls(
    tmp_path: Path,
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _FeedbackWriter(
        [f"<result><block>Вариант {index}</block></result>" for index in range(1, 5)]
    )
    accepted = _verdict(88, ())
    verdicts = [
        _verdict(70, ("total",)),
        _verdict(74, ("hook",)),
        _verdict(76, ("total",)),
        accepted,
    ]

    outcome = generate_outcome(
        profile,
        writer,
        gate=lambda _: verdicts.pop(0),
        attempts=4,
        pause=0,
        sleep=lambda _: None,
    )

    assert isinstance(outcome, TextOutcome)
    assert outcome.attempts == 4
    assert outcome.verdict is accepted
    assert outcome.overlay.blocks[0].lines == ("Вариант 4",)


def test_generate_overlay_still_returns_only_the_card(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _Writer(["<result><block>Текст карточки</block></result>"])

    overlay = generate_overlay(profile, writer, attempts=1, pause=0, sleep=lambda _: None)

    assert isinstance(overlay, _Overlay)
    assert overlay.blocks[0].lines == ("Текст карточки",)


def test_gate_rejecting_every_attempt_fails_the_item(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _FeedbackWriter(["<result><block>Один вариант</block></result>"])

    with pytest.raises(TextError, match="Jade 70/100"):
        generate_overlay(
            profile,
            writer,
            gate=lambda _: _verdict(70, ("total",)),
            attempts=1,
            pause=0,
            sleep=lambda _: None,
        )


def test_unavailable_judge_is_retried(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _FeedbackWriter(
        ["<result><block>Первый</block></result>", "<result><block>Второй</block></result>"]
    )
    calls = 0

    def gate(_: Any) -> JadeVerdict:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TextError("судья недоступен")
        return _verdict(88, ())

    overlay = generate_overlay(
        profile,
        writer,
        gate=gate,
        attempts=2,
        pause=0,
        sleep=lambda _: None,
    )

    assert overlay.blocks[0].lines == ("Второй",)
    assert calls == 2


def test_overlay_is_saved_as_json(tmp_path: Path) -> None:
    path = tmp_path / "text" / "video.json"
    overlay = _Overlay(blocks=(_TextBlock(lines=("Строка",)),))

    save_overlay(path, overlay)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {"blocks": [{"lines": ["Строка"]}]}


@pytest.mark.parametrize(
    "raw",
    [
        "<result><block>Привет OK</block></result>",
        "<result><block>Привет Instagram</block></result>",
        "<result><block>Привет 世界</block></result>",
        "<result><block>Привет \ufffd</block></result>",
        "<result><block>Привет κόσμε</block></result>",
        "Привет OK",
        "世界世界",
    ],
)
def test_answers_with_foreign_letters_are_rejected(raw: str) -> None:
    assert parse_overlays(raw) == ()


def test_punctuation_numbers_and_emoji_are_allowed() -> None:
    raw = "<result><block>Мне 25 — «привет»… 😊</block></result>"

    overlays = parse_overlays(raw)

    assert overlays[0].blocks[0].lines == ("Мне 25 — «привет»… 😊",)


def test_foreign_result_rejects_the_whole_answer() -> None:
    raw = "<result><block>Привет OK</block></result><result><block>Привет мир</block></result>"

    assert parse_overlays(raw) == ()


def test_fenced_answer_with_attributes_and_preamble_is_accepted() -> None:
    raw = (
        "Here is the card:\n"
        "```xml\n"
        '<result lang="ru"><block tone="warm">Привет мир</block></result>\n'
        "```\n"
    )

    overlays = parse_overlays(raw)

    assert len(overlays) == 1
    assert overlays[0].blocks[0].lines == ("Привет мир",)


def test_fenced_plain_answer_is_accepted() -> None:
    raw = "```\nПросто текст без тегов\n```"

    overlays = parse_overlays(raw)

    assert overlays[0].blocks[0].lines == ("Просто текст без тегов",)


def test_foreign_answer_is_retried_like_an_empty_one(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _Writer(
        [
            "<result><block>Привет OK</block></result>",
            "<result><block>Привет 世界</block></result>",
            "<result><block>Привет мир</block></result>",
        ]
    )
    pauses: list[float] = []

    overlay = generate_overlay(profile, writer, attempts=3, pause=0.5, sleep=pauses.append)

    assert writer.calls == 3
    assert pauses == [0.5, 0.5]
    assert overlay.blocks[0].lines == ("Привет мир",)


def test_only_foreign_answers_exhaust_the_attempts(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _Writer(["<result><block>Привет OK</block></result>"] * 3)

    with pytest.raises(TextError, match="не получен"):
        generate_overlay(profile, writer, attempts=3, pause=0, sleep=lambda _: None)

    assert writer.calls == 3


class _JudgeFactory:
    """Fake judge factory with queued answers per model/effort call."""

    def __init__(self, *answers: str | Exception) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str | None]] = []
        self.user_prompts: list[str] = []

    def __call__(self, model: str, effort: str | None) -> _FeedbackWriter:
        self.calls.append((model, effort))
        answer = self.answers.pop(0)

        class _Judge:
            def write(inner, system_prompt: str, user_prompt: str = "") -> str:
                del system_prompt
                self.user_prompts.append(user_prompt)
                if isinstance(answer, Exception):
                    raise answer
                return answer

        return _Judge()  # type: ignore[return-value]


def _check(
    check_id: str = "jade",
    *,
    criteria: tuple[str, ...] = ("hook",),
    floors: dict[str, int] | None = None,
    pass_score: int = 80,
    model: str | None = None,
    reasoning_effort: str | None = None,
    name: str | None = None,
) -> ProfileCheck:
    return ProfileCheck(
        id=check_id,
        kind="llm",
        enabled=True,
        stage="text",
        prompt="РУБРИКА",
        criteria=criteria,
        floors=floors or {},
        pass_score=pass_score,
        model=model,
        reasoning_effort=reasoning_effort,
        name=name,
    )


def _judge_answer(scores: dict[str, int], reasons: dict[str, str] | None = None) -> str:
    return json.dumps(
        {"scores": scores, "reasons": reasons or dict.fromkeys(scores, "ok")},
        ensure_ascii=False,
    )


def test_empty_checks_accept_without_a_judge(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _FeedbackWriter(["<result><block>Текст карточки</block></result>"])

    outcome = generate_outcome(
        profile,
        writer,
        checks=(),
        judge_for=lambda model, effort: pytest.fail("no judge expected"),
        rng=random.Random(1),
    )

    assert outcome.overlay.blocks[0].lines == ("Текст карточки",)
    assert outcome.verdict is None
    assert outcome.check_verdicts == ()
    assert outcome.attempts == 1


def test_checks_failure_feedback_goes_to_writer_and_all_verdicts_are_returned(
    tmp_path: Path,
) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _FeedbackWriter(
        [
            "<result><block>Первый вариант</block></result>",
            "<result><block>Второй вариант</block></result>",
        ]
    )
    factory = _JudgeFactory(
        _judge_answer({"hook": 9, "logic": 9}),
        _judge_answer({"hook": 5, "logic": 5}, {"logic": "слабо"}),
        _judge_answer({"hook": 9, "logic": 9}),
        _judge_answer({"hook": 9, "logic": 9}),
    )
    checks = (
        _check(
            "jade",
            criteria=("hook",),
            floors={"hook": 6},
            model="jade-model",
            reasoning_effort="high",
        ),
        _check(
            "logic",
            criteria=("logic",),
            floors={"logic": 6},
            model="logic-model",
            reasoning_effort="low",
            name="Logic",
        ),
    )

    outcome = generate_outcome(
        profile,
        writer,
        checks=checks,
        judge_for=factory,
        default_model="default-judge",
        default_effort="high",
        rules="ПРАВИЛА КАРТОЧКИ",
        attempts=2,
        pause=0,
        sleep=lambda _: None,
        rng=random.Random(1),
    )

    assert outcome.attempts == 2
    assert outcome.overlay.blocks[0].lines == ("Второй вариант",)
    assert [verdict.check_id for verdict in outcome.check_verdicts] == ["jade", "logic"]
    assert outcome.verdict is outcome.check_verdicts[0]
    assert outcome.verdict.model == "jade-model"
    assert factory.calls == [
        ("jade-model", "high"),
        ("logic-model", "low"),
        ("jade-model", "high"),
        ("logic-model", "low"),
    ]
    assert writer.user_prompts[0] == ""
    assert "Logic" in writer.user_prompts[1]
    assert "logic" in writer.user_prompts[1]


def test_judge_text_error_is_feedback_and_retried(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _FeedbackWriter(
        [
            "<result><block>Первый вариант</block></result>",
            "<result><block>Второй вариант</block></result>",
        ]
    )
    factory = _JudgeFactory(
        TextError("судья лёг"),
        _judge_answer({"hook": 9}),
    )

    outcome = generate_outcome(
        profile,
        writer,
        checks=(_check(),),
        judge_for=factory,
        default_model="default-judge",
        default_effort="high",
        attempts=2,
        pause=0,
        sleep=lambda _: None,
    )

    assert outcome.attempts == 2
    assert outcome.overlay.blocks[0].lines == ("Второй вариант",)
    assert writer.user_prompts[1].startswith("судья недоступен:")
    assert "судья лёг" in writer.user_prompts[1]
    assert outcome.verdict is not None and outcome.verdict.check_id == "jade"


def test_second_check_judge_error_is_feedback_and_retried(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _FeedbackWriter(
        [
            "<result><block>Первый вариант</block></result>",
            "<result><block>Второй вариант</block></result>",
        ]
    )
    factory = _JudgeFactory(
        _judge_answer({"hook": 9}),
        TextError("вторая проверка лёг"),
        _judge_answer({"hook": 9}),
        _judge_answer({"logic": 9}),
    )
    checks = (
        _check("jade", criteria=("hook",)),
        _check("logic", criteria=("logic",), name="Logic"),
    )

    outcome = generate_outcome(
        profile,
        writer,
        checks=checks,
        judge_for=factory,
        default_model="default-judge",
        attempts=2,
        pause=0,
        sleep=lambda _: None,
    )

    assert outcome.attempts == 2
    assert outcome.overlay.blocks[0].lines == ("Второй вариант",)
    assert writer.user_prompts[1].startswith("судья недоступен:")
    assert "вторая проверка лёг" in writer.user_prompts[1]
    assert [verdict.check_id for verdict in outcome.check_verdicts] == ["jade", "logic"]


def test_four_failed_judgements_raise_text_error(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _FeedbackWriter(
        [f"<result><block>Вариант {index}</block></result>" for index in range(4)]
    )
    failing = _judge_answer({"hook": 1})
    factory = _JudgeFactory(failing, failing, failing, failing)

    with pytest.raises(TextError, match="jade 10/100"):
        generate_outcome(
            profile,
            writer,
            checks=(_check(),),
            judge_for=factory,
            default_model="default-judge",
            attempts=4,
            pause=0,
            sleep=lambda _: None,
        )


def test_default_judge_model_and_effort_apply_when_check_does_not_override(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _FeedbackWriter(["<result><block>Текст карточки</block></result>"])
    factory = _JudgeFactory(_judge_answer({"hook": 9}))

    generate_outcome(
        profile,
        writer,
        checks=(_check(),),
        judge_for=factory,
        default_model="default-judge",
        default_effort="high",
        attempts=1,
        pause=0,
        sleep=lambda _: None,
    )

    assert factory.calls == [("default-judge", "high")]


def test_broken_check_data_raises_profile_error(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    writer = _FeedbackWriter(["<result><block>Текст карточки</block></result>"])

    with pytest.raises(ProfileError, match="criteria"):
        generate_outcome(
            profile,
            writer,
            checks=(_check(criteria=()),),
            judge_for=_JudgeFactory(_judge_answer({"hook": 9})),
            default_model="default-judge",
        )
