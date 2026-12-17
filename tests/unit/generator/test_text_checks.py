"""Universal LLM text checks: criteria, floors, feedback and judge factory."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest
from tests.unit.generator.helpers import make_profile

from content_factory.config.settings import GeneratorSettings
from content_factory.exceptions.generator import ProfileError, TextError
from content_factory.schemas.generator.text import DEFAULT_USER_MESSAGE
from content_factory.schemas.profiles.checks import REASONING_EFFORTS, ProfileCheck
from content_factory.services.generator.profile_checks import run_text_checks
from content_factory.services.generator.profiles import load_profile


class _Judge:
    """Fake judge port returning queued answers and recording prompts."""

    def __init__(self, answer: str | Exception) -> None:
        self.answer = answer
        self.system_prompts: list[str] = []
        self.user_prompts: list[str] = []

    def write(self, system_prompt: str, user_prompt: str = DEFAULT_USER_MESSAGE) -> str:
        self.system_prompts.append(system_prompt)
        self.user_prompts.append(user_prompt)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class _JudgeFactory:
    """Fake factory recording ``(model, reasoning_effort)`` calls."""

    def __init__(self, *answers: str | Exception) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str | None]] = []
        self.judges: list[_Judge] = []

    def __call__(self, model: str, reasoning_effort: str | None) -> _Judge:
        self.calls.append((model, reasoning_effort))
        judge = _Judge(self.answers.pop(0))
        self.judges.append(judge)
        return judge


def _check(
    check_id: str = "jade",
    *,
    criteria: tuple[str, ...] = ("hook", "scene"),
    floors: Mapping[str, int] | None = None,
    pass_score: int | None = 80,
    model: str | None = None,
    reasoning_effort: str | None = None,
    name: str | None = None,
    rubric: str | None = "РУБРИКА ПРОВЕРКИ",
) -> ProfileCheck:
    return ProfileCheck(
        id=check_id,
        kind="llm",
        enabled=True,
        stage="text",
        rubric=rubric,
        criteria=criteria,
        floors=dict(floors or {}),
        pass_score=pass_score,
        model=model,
        reasoning_effort=reasoning_effort,
        name=name,
    )


def _answer(
    scores: Mapping[str, int],
    reasons: Mapping[str, str] | None = None,
    issues: object = None,
    **extra: object,
) -> str:
    payload: dict[str, object] = {"scores": dict(scores)}
    if reasons is not None:
        payload["reasons"] = dict(reasons)
    if issues is not None:
        payload["issues"] = issues
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


def test_empty_checks_pass_without_calling_the_judge() -> None:
    factory = _JudgeFactory()

    result = run_text_checks(
        [],
        text="ТЕКСТ",
        rules="ПРАВИЛА",
        judge_for=factory,
        default_effort="high",
    )

    assert result.passed is True
    assert result.verdicts == ()
    assert result.feedback() == ""
    assert factory.calls == []


def test_single_check_returns_full_verdict_and_sends_rubric_rules_and_text() -> None:
    factory = _JudgeFactory(
        _answer(
            {"hook": 9, "scene": 8},
            {"hook": "цепляет", "scene": "конкретно"},
            issues=["мелкая шероховатость"],
        )
    )

    result = run_text_checks(
        [_check(name="Jade")],
        text="ПРОВЕРЯЕМЫЙ ТЕКСТ",
        rules="ПРАВИЛА КАРТОЧКИ",
        judge_for=factory,
    )

    assert result.passed is True
    verdict = result.verdicts[0]
    assert verdict.check_id == "jade"
    assert verdict.name == "Jade"
    assert verdict.score == 85
    assert verdict.passed is True
    assert verdict.failed == ()
    assert verdict.failed_criteria == ()
    assert verdict.scores == {"hook": 9, "scene": 8}
    assert verdict.reasons == {"hook": "цепляет", "scene": "конкретно"}
    assert verdict.issues == ("мелкая шероховатость",)
    assert verdict.model == "deepseek-v4.1-flash"
    assert verdict.reasoning_effort is None
    assert result.feedback() == ""
    judge = factory.judges[0]
    assert judge.system_prompts == ["РУБРИКА ПРОВЕРКИ"]
    assert "ПРАВИЛА КАРТОЧКИ" in judge.user_prompts[0]
    assert "ПРОВЕРЯЕМЫЙ ТЕКСТ" in judge.user_prompts[0]


def test_custom_criteria_floors_and_pass_score_use_check_data() -> None:
    factory = _JudgeFactory(
        _answer(
            {"clarity": 9, "branding": 6, "tone": 8, "cta": 9},
            {"branding": "чужой логотип"},
        )
    )
    check = _check(
        "logic",
        criteria=("clarity", "branding", "tone", "cta"),
        floors={"clarity": 8, "branding": 7},
        pass_score=75,
        name="Logic",
    )

    result = run_text_checks([check], text="ТЕКСТ", rules="ПРАВИЛА", judge_for=factory)

    verdict = result.verdicts[0]
    assert verdict.score == 80
    assert verdict.passed is False
    assert verdict.failed == ("branding",)
    assert verdict.failed_criteria == ("branding",)
    assert result.passed is False


def test_total_below_pass_score_adds_total_and_missing_floor_defaults_to_zero() -> None:
    factory = _JudgeFactory(_answer({"a": 7, "b": 7, "c": 7}))
    check = _check(
        "custom",
        criteria=("a", "b", "c"),
        floors={"a": 7},
        pass_score=75,
    )

    result = run_text_checks([check], text="ТЕКСТ", rules="ПРАВИЛА", judge_for=factory)

    verdict = result.verdicts[0]
    assert verdict.score == 70
    assert verdict.failed == ("total",)
    assert result.passed is False


def test_pass_score_edges_accept_and_reject_as_configured() -> None:
    low = _check("low", criteria=("a",), floors={"a": 5}, pass_score=0)
    low_result = run_text_checks(
        [low],
        text="ТЕКСТ",
        rules="ПРАВИЛА",
        judge_for=_JudgeFactory(_answer({"a": 5})),
    )
    high = _check("high", criteria=("a",), floors={"a": 10}, pass_score=100)
    high_result = run_text_checks(
        [high],
        text="ТЕКСТ",
        rules="ПРАВИЛА",
        judge_for=_JudgeFactory(_answer({"a": 9})),
    )

    assert low_result.passed is True
    assert high_result.passed is False
    assert high_result.verdicts[0].failed == ("a", "total")


def test_two_checks_run_in_order_and_failure_of_second_rejects_the_card() -> None:
    factory = _JudgeFactory(
        _answer({"hook": 9, "scene": 9}, {"hook": "хорошо"}),
        _answer(
            {"clarity": 9, "branding": 4},
            {"branding": "нет бренда"},
            issues=["нет CTA"],
        ),
    )
    checks = [
        _check("jade", name="Jade", floors={"hook": 6}),
        _check(
            "logic",
            name="Logic",
            criteria=("clarity", "branding"),
            floors={"branding": 7},
            pass_score=80,
        ),
    ]

    result = run_text_checks(
        checks,
        text="ТЕКСТ",
        rules="ПРАВИЛА",
        judge_for=factory,
    )

    assert [verdict.check_id for verdict in result.verdicts] == ["jade", "logic"]
    assert result.verdicts[0].passed is True
    assert result.verdicts[1].passed is False
    assert result.passed is False
    assert factory.calls == [("deepseek-v4.1-flash", None), ("deepseek-v4.1-flash", None)]
    feedback = result.feedback()
    assert "Logic" in feedback
    assert "logic" in feedback
    assert str(result.verdicts[1].score) in feedback
    assert "branding" in feedback
    assert "нет бренда" in feedback
    assert "нет CTA" in feedback
    assert "Перепиши" in feedback


def test_feedback_lists_every_failed_check() -> None:
    factory = _JudgeFactory(
        _answer({"hook": 3, "scene": 9}, {"hook": "нет крючка"}),
        _answer({"clarity": 2}, {"clarity": "неясно"}, issues=["вода"]),
    )
    checks = [
        _check("jade", name="Jade", floors={"hook": 6}),
        _check("logic", name="Logic", criteria=("clarity",), floors={"clarity": 7}),
    ]

    result = run_text_checks(checks, text="ТЕКСТ", rules="ПРАВИЛА", judge_for=factory)

    feedback = result.feedback()
    assert result.passed is False
    assert "Jade" in feedback and "Logic" in feedback
    assert "нет крючка" in feedback and "неясно" in feedback
    assert "вода" in feedback
    assert feedback.count("Перепиши") == 2


def test_issues_without_reasons_and_json_fence_and_extra_keys_are_tolerated() -> None:
    raw = (
        "Вот вердикт:\n```json\n"
        + _answer({"hook": 9, "scene": 9}, issues=["первое", " "], extra={"ignored": True})
        + "\n```\nГотово."
    )
    factory = _JudgeFactory(raw)

    result = run_text_checks([_check()], text="ТЕКСТ", rules="ПРАВИЛА", judge_for=factory)

    verdict = result.verdicts[0]
    assert verdict.passed is True
    assert verdict.reasons == {}
    assert verdict.issues == ("первое",)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("оценка: всё хорошо", "JSON"),
        (
            json.dumps({"scores": {"hook": 8}, "reasons": {}}),
            "scene",
        ),
        (
            json.dumps({"scores": {"hook": 8, "scene": True}}),
            "scene",
        ),
        (
            json.dumps({"scores": {"hook": 8, "scene": 8.5}}),
            "scene",
        ),
        (
            json.dumps({"scores": {"hook": 8, "scene": "8"}}),
            "scene",
        ),
        (
            json.dumps({"scores": {"hook": 8, "scene": 11}}),
            "scene",
        ),
        (
            json.dumps({"scores": {"hook": 8, "scene": -1}}),
            "scene",
        ),
    ],
)
def test_invalid_judge_answers_raise_text_error(raw: str, message: str) -> None:
    factory = _JudgeFactory(raw)

    with pytest.raises(TextError, match=message):
        run_text_checks([_check()], text="ТЕКСТ", rules="ПРАВИЛА", judge_for=factory)


def test_judge_factory_receives_check_model_and_reasoning_effort() -> None:
    factory = _JudgeFactory(
        _answer({"hook": 9, "scene": 9}),
        _answer({"hook": 9, "scene": 9}),
        _answer({"hook": 9, "scene": 9}),
    )
    checks = [
        _check("explicit", model="judge-x", reasoning_effort="low"),
        _check("fallback", model=None, reasoning_effort=None),
        _check("blank", model="  ", reasoning_effort=None),
    ]

    result = run_text_checks(
        checks,
        text="ТЕКСТ",
        rules="ПРАВИЛА",
        judge_for=factory,
        default_effort="high",
    )

    assert factory.calls == [
        ("judge-x", "low"),
        ("deepseek-v4.1-flash", "high"),
        ("deepseek-v4.1-flash", "high"),
    ]
    assert result.verdicts[0].model == "judge-x"
    assert result.verdicts[0].reasoning_effort == "low"
    assert result.verdicts[1].reasoning_effort == "high"


def test_default_judge_model_from_settings_is_used_when_check_model_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GENERATOR_JUDGE_MODEL", "judge-from-settings")
    settings = GeneratorSettings(OPENAI_BASE_URL="http://api.test/v1")
    factory = _JudgeFactory(_answer({"hook": 9, "scene": 9}))

    result = run_text_checks(
        [_check(model="  ")],
        text="ТЕКСТ",
        rules="ПРАВИЛА",
        judge_for=factory,
        default_model=settings.judge_model,
    )

    assert settings.judge_model == "judge-from-settings"
    assert factory.calls == [("judge-from-settings", None)]
    assert result.verdicts[0].model == "judge-from-settings"


def test_default_judge_model_is_read_from_env_without_default_model_argument(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GENERATOR_JUDGE_MODEL", "judge-from-env")
    factory = _JudgeFactory(_answer({"hook": 9, "scene": 9}))

    result = run_text_checks(
        [_check(model=None)],
        text="ТЕКСТ",
        rules="ПРАВИЛА",
        judge_for=factory,
    )

    assert factory.calls == [("judge-from-env", None)]
    assert result.verdicts[0].model == "judge-from-env"


def test_no_reasoning_effort_is_passed_when_check_and_default_are_empty() -> None:
    factory = _JudgeFactory(_answer({"hook": 9, "scene": 9}))

    run_text_checks(
        [_check(reasoning_effort=None)],
        text="ТЕКСТ",
        rules="ПРАВИЛА",
        judge_for=factory,
        default_effort=None,
    )

    assert factory.calls == [("deepseek-v4.1-flash", None)]


def test_judge_errors_propagate_to_the_caller() -> None:
    factory = _JudgeFactory(TextError("сеть недоступна"))

    with pytest.raises(TextError, match="сеть недоступна"):
        run_text_checks([_check()], text="ТЕКСТ", rules="ПРАВИЛА", judge_for=factory)


@pytest.mark.parametrize("effort", REASONING_EFFORTS)
def test_profile_check_accepts_known_reasoning_efforts(effort: str) -> None:
    check = ProfileCheck(
        id="judge",
        kind="llm",
        enabled=True,
        stage="text",
        criteria=("clarity",),
        reasoning_effort=effort,
    )

    assert check.reasoning_effort == effort


def test_text_checks_reject_unknown_reasoning_effort() -> None:
    factory = _JudgeFactory()

    with pytest.raises(ProfileError, match="reasoning_effort"):
        run_text_checks(
            [_check(reasoning_effort="extreme")],
            text="ТЕКСТ",
            rules="ПРАВИЛА",
            judge_for=factory,
        )
    assert factory.calls == []


def test_profile_loader_validates_text_check_reasoning_effort_and_criteria(
    tmp_path: Path,
) -> None:
    root = tmp_path / "profiles"
    make_profile(
        root,
        extra={
            "checks": [
                {
                    "id": "logic",
                    "kind": "llm",
                    "stage": "text",
                    "rubric": "Оцени логику.",
                    "criteria": ["clarity"],
                    "reasoning_effort": "high",
                }
            ]
        },
    )

    loaded = load_profile("dating/profile_2", root)

    assert loaded.checks[0].reasoning_effort == "high"

    bad_root = tmp_path / "bad_profiles"
    make_profile(
        bad_root,
        extra={
            "checks": [
                {
                    "id": "logic",
                    "kind": "llm",
                    "stage": "text",
                    "criteria": ["clarity"],
                    "reasoning_effort": "extreme",
                }
            ]
        },
    )
    with pytest.raises(ProfileError, match="reasoning_effort"):
        load_profile("dating/profile_2", bad_root)

    empty_root = tmp_path / "empty_profiles"
    make_profile(
        empty_root,
        extra={
            "checks": [
                {
                    "id": "logic",
                    "kind": "llm",
                    "stage": "text",
                    "rubric": "Оцени логику.",
                    "floors": {"ghost": 5},
                }
            ]
        },
    )
    with pytest.raises(ProfileError, match="floors|criteria"):
        load_profile("dating/profile_2", empty_root)
