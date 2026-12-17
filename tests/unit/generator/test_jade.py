"""Jade gate: rubric prompt, verdict parsing, floors and the score threshold."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.unit.generator.helpers import fixture_profile, make_profile

from content_factory.exceptions.generator import TextError
from content_factory.schemas.generator.jade import (
    CRITERIA,
    FLOORS,
    PASS_SCORE,
    JadeSettings,
    JadeVerdict,
)
from content_factory.services.generator.jade import (
    default_check_rubric,
    judge_card,
    parse_verdict,
    rubric_text,
)
from content_factory.services.generator.profiles import load_profile
from content_factory.services.generator.texts import _Overlay, _TextBlock


def _scores(**overrides: int) -> dict[str, int]:
    values = dict.fromkeys(CRITERIA, 9)
    values.update(overrides)
    return values


def _answer(scores: dict[str, int], reasons: dict[str, str] | None = None) -> str:
    return json.dumps(
        {
            "scores": scores,
            "reasons": reasons or {name: f"пояснение {name}" for name in CRITERIA},
        },
        ensure_ascii=False,
    )


def _card() -> _Overlay:
    blocks = [_TextBlock(lines=("ТЫ ВСЁ ВРЕМЯ ОТЧИТЫВАЕШЬСЯ",))]
    blocks.extend(_TextBlock(lines=(f"Факт {index}", f"Панч {index}")) for index in range(6))
    return _Overlay(blocks=tuple(blocks))


def test_passing_verdict_keeps_every_score_and_reason() -> None:
    verdict = parse_verdict(_answer(_scores(voice=8)))

    assert verdict.passed is True
    assert verdict.failed == ()
    assert verdict.score >= PASS_SCORE
    assert verdict.scores["hook"] == 9
    assert verdict.reasons["voice"] == "пояснение voice"


def test_floor_rejects_a_high_total() -> None:
    verdict = parse_verdict(_answer(_scores(hook=5)))

    assert verdict.score > PASS_SCORE
    assert verdict.passed is False
    assert verdict.failed == ("hook",)


def test_score_below_threshold_rejects_even_without_floor_breaches() -> None:
    verdict = parse_verdict(_answer(dict.fromkeys(CRITERIA, 7)))

    assert verdict.passed is False
    assert verdict.failed == ("total",)


def test_total_is_a_share_of_seventy_points() -> None:
    verdict = parse_verdict(_answer(_scores(hook=5, scene=7)))

    assert verdict.score == round((5 + 7 + 9 * 5) * 100 / 70)


def test_json_fence_and_surrounding_text_are_tolerated() -> None:
    raw = f"Вот оценка:\n```json\n{_answer(_scores())}\n```\nГотово."

    verdict = parse_verdict(raw)

    assert verdict.passed is True


def test_missing_criterion_is_a_bad_judge_answer() -> None:
    scores = _scores()
    del scores["punch"]

    with pytest.raises(TextError, match="punch"):
        parse_verdict(_answer(scores))


def test_out_of_range_and_non_integer_scores_are_rejected() -> None:
    with pytest.raises(TextError, match="scene"):
        parse_verdict(_answer(_scores(scene=11)))
    with pytest.raises(TextError, match="format"):
        parse_verdict(_answer({**_scores(), "format": True}))  # type: ignore[dict-item]


def test_non_json_answer_is_rejected() -> None:
    with pytest.raises(TextError, match="JSON"):
        parse_verdict("оценка: всё хорошо")


def test_feedback_names_the_score_and_the_failed_criteria() -> None:
    verdict = parse_verdict(_answer(_scores(hook=4), {"hook": "нет крючка"}))

    feedback = verdict.feedback()

    assert "Jade" in feedback
    assert str(verdict.score) in feedback
    assert "hook" in feedback
    assert "нет крючка" in feedback


class _Judge:
    """Judge port that returns the queued answers and records the prompts."""

    def __init__(self, answers: list[str | Exception]) -> None:
        self.answers = answers
        self.prompts: list[str] = []
        self.system_prompts: list[str] = []

    def write(self, system_prompt: str, user_prompt: str = "") -> str:
        self.system_prompts.append(system_prompt)
        self.prompts.append(user_prompt)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_judge_card_passes_the_profile_rules_and_the_card_text(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles", extra={"jade": True})
    judge = _Judge([_answer(_scores())])

    verdict = judge_card(profile, _card(), judge)

    assert isinstance(verdict, JadeVerdict)
    assert verdict.passed is True
    assert "Сгенерируй текст карточки." in judge.prompts[0]
    assert "ТЫ ВСЁ ВРЕМЯ ОТЧИТЫВАЕШЬСЯ" in judge.prompts[0]
    assert "Факт 0" in judge.prompts[0]


def test_judge_card_sends_the_profile_rubric_instead_of_the_builtin_one(
    tmp_path: Path,
) -> None:
    root = tmp_path / "profiles"
    make_profile(root, extra={"jade": {"rubric": "jade_rubric.txt"}})
    directory = root / "dating" / "profile_2"
    (directory / "jade_rubric.txt").write_text("МОЯ РУБРИКА: оцени сцены.", encoding="utf-8")
    profile = load_profile("dating/profile_2", root)
    judge = _Judge([_answer(_scores())])

    judge_card(profile, _card(), judge)

    assert judge.system_prompts == ["МОЯ РУБРИКА: оцени сцены."]
    assert "Jade" not in judge.system_prompts[0]


def test_judge_card_prefers_explicit_qa_card_over_jade_rubric(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, extra={"jade": {"rubric": "jade_rubric.txt"}})
    directory = root / "dating" / "profile_2"
    (directory / "jade_rubric.txt").write_text("ФАЙЛОВАЯ РУБРИКА", encoding="utf-8")
    (directory / "prompts.yaml").write_text(
        "qa:\n  - id: judge\n    title: Судья\n    body: РУБРИКА ИЗ БИБЛИОТЕКИ\n",
        encoding="utf-8",
    )
    profile = load_profile("dating/profile_2", root)
    judge = _Judge([_answer(_scores())])

    assert rubric_text(profile) == "РУБРИКА ИЗ БИБЛИОТЕКИ"

    judge_card(profile, _card(), judge)

    assert judge.system_prompts == ["РУБРИКА ИЗ БИБЛИОТЕКИ"]


def test_custom_floors_and_threshold_reject_what_defaults_accept() -> None:
    raw = _answer(_scores(hook=6, scene=7))

    assert parse_verdict(raw).passed is True

    verdict = parse_verdict(
        raw,
        JadeSettings(floors={**FLOORS, "hook": 7}, pass_score=90),
    )

    assert verdict.score == 83
    assert verdict.failed == ("hook", "total")


def test_default_settings_keep_the_shared_floors_and_threshold() -> None:
    raw = _answer(_scores(hook=5))

    assert parse_verdict(raw, JadeSettings()).failed == parse_verdict(raw).failed == ("hook",)


def test_floors_and_pass_score_are_the_documented_values() -> None:
    assert CRITERIA == ("hook", "scene", "punch", "voice", "audience", "variety", "format")
    assert PASS_SCORE == 80
    assert set(FLOORS) == set(CRITERIA)
    assert all(0 < floor <= 10 for floor in FLOORS.values())


def test_verdict_is_immutable() -> None:
    verdict = parse_verdict(_answer(_scores()))

    with pytest.raises((AttributeError, TypeError)):
        verdict.score = 0  # type: ignore[misc]


def test_custom_llm_criteria_floors_and_rubric_work_without_breaking_jade() -> None:
    with pytest.raises(TextError, match="clarity"):
        parse_verdict(_answer(_scores()), JadeSettings(criteria=("clarity",)))

    raw = json.dumps(
        {"scores": {"clarity": 8, "branding": 6}, "reasons": {"clarity": "ок"}},
        ensure_ascii=False,
    )
    settings = JadeSettings(
        criteria=("clarity", "branding"),
        floors={"clarity": 7, "branding": 7},
        pass_score=80,
        rubric="Оцени копию.",
    )
    verdict = parse_verdict(raw, settings)

    assert verdict.passed is False and verdict.failed == ("branding", "total")
    assert verdict.criteria == ("clarity", "branding")
    assert verdict.score == 70


def test_default_check_rubric_contains_valid_json_example() -> None:
    rubric = default_check_rubric(("clarity", "branding"))

    example = json.loads(rubric.splitlines()[-1])

    assert set(example["scores"]) == {"clarity", "branding"}
    assert set(example["reasons"]) == {"clarity", "branding"}
