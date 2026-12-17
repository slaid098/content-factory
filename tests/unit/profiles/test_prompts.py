"""Prompt files and appearance card overrides of a generator profile."""

from __future__ import annotations

import random
import stat
from pathlib import Path

import pytest
import yaml
from tests.unit.common.profile_helpers import make_uniq_profile
from tests.unit.generator.helpers import make_profile

from content_factory.exceptions.errors import ProfileStorageError, ProfileValidationError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.services.profiles.prompts import read_profile_prompts
from content_factory.services.profiles.service import get_profile_view
from content_factory.utils import prompts


def _profile_dir(tmp_path: Path) -> Path:
    return make_profile(tmp_path / "profiles")


def test_template_falls_back_to_legacy_video_prompt(tmp_path: Path) -> None:
    directory = _profile_dir(tmp_path)
    (directory / "prompt_template.txt").unlink()
    (directory / "video_prompt.txt").write_text("legacy {age}", encoding="utf-8")

    filename, text = prompts.read_template_file(directory)

    assert filename == "video_prompt.txt"
    assert text == "legacy {age}"


def test_empty_template_is_rejected(tmp_path: Path) -> None:
    directory = _profile_dir(tmp_path)
    (directory / "prompt_template.txt").write_text("  \n", encoding="utf-8")

    with pytest.raises(ProfileError, match="пустой промпт"):
        prompts.read_template_file(directory)


def test_uniq_profile_has_no_template_or_card_prompts(tmp_path: Path) -> None:
    make_uniq_profile(tmp_path)

    result = read_profile_prompts(tmp_path, "uniq/shorts_ru")

    assert result.template is None
    assert result.cards == ()
    assert result.photo is None


def test_missing_text_prompt_is_rejected(tmp_path: Path) -> None:
    directory = _profile_dir(tmp_path)
    (directory / "text_prompt.txt").unlink()

    with pytest.raises(ProfileError, match="нет text_prompt.txt"):
        prompts.read_text_prompt_file(directory)


def test_missing_override_file_reads_as_empty(tmp_path: Path) -> None:
    directory = _profile_dir(tmp_path)

    assert prompts.read_look_overrides(directory) == {}


def test_look_overrides_are_read_and_written_with_the_original_mode(tmp_path: Path) -> None:
    directory = _profile_dir(tmp_path)
    path = directory / prompts.OVERRIDES_FILENAME
    path.write_text("prompts: {}\n", encoding="utf-8")
    path.chmod(0o640)

    prompts.write_look_overrides(directory, {"c02": "second", "c01": "first"})

    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
        "prompts": {"c01": "first", "c02": "second"}
    }
    assert prompts.read_look_overrides(directory) == {"c01": "first", "c02": "second"}
    assert list(directory.glob(f".{prompts.OVERRIDES_FILENAME}.*.tmp")) == []


def test_broken_override_file_is_reported(tmp_path: Path) -> None:
    directory = _profile_dir(tmp_path)
    (directory / prompts.OVERRIDES_FILENAME).write_text("prompts: [", encoding="utf-8")

    with pytest.raises(ProfileError, match="overrides"):
        prompts.read_look_overrides(directory)


def test_override_value_must_be_a_non_empty_string(tmp_path: Path) -> None:
    directory = _profile_dir(tmp_path)
    (directory / prompts.OVERRIDES_FILENAME).write_text("prompts: {c01: 42}\n", encoding="utf-8")

    with pytest.raises(ProfileError, match="c01"):
        prompts.read_look_overrides(directory)


def test_failed_replace_keeps_the_old_file_and_removes_the_temporary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = _profile_dir(tmp_path)
    path = directory / "prompt_template.txt"
    original = path.read_text(encoding="utf-8")

    def fail(self: Path, target: Path) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", fail)

    with pytest.raises(ProfileStorageError):
        prompts.write_text_file(path, "new prompt")

    assert path.read_text(encoding="utf-8") == original
    assert list(directory.glob(".prompt_template.txt.*.tmp")) == []


@pytest.mark.parametrize("text", ["", "   ", "\n\t "])
def test_blank_prompt_text_is_rejected(text: str) -> None:
    with pytest.raises(ProfileValidationError, match="пустым"):
        prompts.validate_prompt_text(text)


def test_prompt_text_over_the_limit_is_rejected() -> None:
    with pytest.raises(ProfileValidationError, match="20000"):
        prompts.validate_prompt_text("x" * 20_001)


def test_prompt_text_keeps_the_original_whitespace() -> None:
    text = "  first line\nsecond line  "

    assert prompts.validate_prompt_text(text) == text


def test_age_phrases_cover_the_profile_window() -> None:
    assert prompts.age_text(27) == "in her late twenties"
    assert prompts.age_text(30) == "around thirty"
    assert prompts.age_text(31) == "around thirty"
    assert prompts.age_text(32) == "in her early thirties"
    assert prompts.age_text(34) == "in her mid-thirties"
    assert prompts.age_text(40) == "in her late thirties"
    assert prompts.age_text("unknown") == ""


def test_render_prompt_fills_placeholders_and_spin_options() -> None:
    text = prompts.render_prompt(
        "A {age}-year-old {age_text}, shot in {day|evening} light.",
        {"age": 31},
        random.Random(0),
    )

    assert "{age}" not in text
    assert "{age_text}" not in text
    assert "around thirty" in text
    assert "{day|evening}" not in text
    assert ("day" in text) != ("evening" in text)


def test_prompt_view_exposes_check_prompts_without_changing_legacy_roles(tmp_path: Path) -> None:
    make_uniq_profile(
        tmp_path,
        checks=[
            {
                "id": "clef_profile",
                "kind": "clef",
                "stage": "qc",
                "questions": {"glitch": "видны артефакты"},
                "thresholds": {"glitch": 0.4},
            },
            {
                "id": "judge_profile",
                "kind": "llm",
                "stage": "qc",
                "rubric": "Оцени качество копии.",
                "criteria": ("clarity",),
            },
            {"id": "mp4", "kind": "deterministic", "stage": "qc"},
        ],
    )

    result = read_profile_prompts(tmp_path, "uniq/shorts_ru")

    assert result.template is None and result.cards == () and result.photo is None
    assert set(result.roles) == {"text", "video", "image", "qa"}
    by_id = {check.id: check for check in result.checks}
    assert set(by_id) == {"clef_profile", "judge_profile"}
    assert by_id["clef_profile"].questions == {"glitch": "видны артефакты"}
    assert by_id["clef_profile"].thresholds == {"glitch": 0.4}
    assert by_id["judge_profile"].rubric == "Оцени качество копии."
    assert by_id["judge_profile"].criteria == ("clarity",)
    assert by_id["judge_profile"].criteria_link == "profile.yaml#checks.judge_profile.criteria"
    assert "profile.yaml#checks.judge_profile.criteria" in by_id["judge_profile"].prompt_links


def test_qa_check_card_includes_pass_score_and_full_criteria_prompts(tmp_path: Path) -> None:
    make_uniq_profile(
        tmp_path,
        checks=[
            {
                "id": "judge_profile",
                "kind": "llm",
                "stage": "qc",
                "name": "Судья копии",
                "rubric": "Оцени качество копии.",
                "criteria": {
                    "clarity": "Полный текст критерия ясности.",
                    "branding": "Полный текст критерия бренда.",
                },
                "floors": {"clarity": 7},
                "pass_score": 85,
            }
        ],
    )

    result = read_profile_prompts(tmp_path, "uniq/shorts_ru")

    qa = result.roles["qa"]
    assert qa.count == 2
    card = next(card for card in qa.cards if card.id == "judge_profile")
    assert "Порог прохождения: 85" in card.body
    assert "clarity: Полный текст критерия ясности." in card.body
    assert "branding: Полный текст критерия бренда." in card.body


def test_script_profile_without_clef_has_an_honest_qa_note(tmp_path: Path) -> None:
    make_profile(
        tmp_path / "profiles",
        "script/profile_1",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "script", "type": "video", "qa": ["mp4"]}],
    )
    make_profile(
        tmp_path / "profiles",
        "script/profile_2",
        method="programmatic",
        pipeline=["generation", "assembly"],
        production=[{"producer": "script", "type": "video", "qa": ["mp4"]}],
    )

    with_text = read_profile_prompts(tmp_path, "script/profile_1")
    without_text = read_profile_prompts(tmp_path, "script/profile_2")

    assert with_text.roles["qa"].note == "рубрика Jade"
    assert "Clef" not in with_text.roles["qa"].note
    assert without_text.roles["qa"].note == "проверки QA не заданы"


def test_uniq_profile_without_text_describes_only_its_real_qa_work(tmp_path: Path) -> None:
    make_uniq_profile(tmp_path, "uniq", "plain", pipeline=["uniq", "qc", "assembly"])

    result = read_profile_prompts(tmp_path, "uniq/plain")

    assert result.roles["qa"].note == "QC копии"
    assert "Jade" not in result.roles["qa"].note
    assert "Clef" not in result.roles["qa"].note


def test_disabled_declarative_checks_are_omitted_from_qa_cards_and_count(
    tmp_path: Path,
) -> None:
    make_uniq_profile(
        tmp_path,
        checks=[
            {
                "id": "clef_off",
                "kind": "clef",
                "stage": "qc",
                "enabled": False,
                "questions": {"glitch": "видны артефакты"},
                "thresholds": {"glitch": 0.4},
            },
            {
                "id": "judge_off",
                "kind": "llm",
                "stage": "qc",
                "enabled": False,
                "rubric": "Отключённая проверка.",
            },
            {
                "id": "judge_on",
                "kind": "llm",
                "stage": "qc",
                "enabled": True,
                "rubric": "Активная проверка.",
            },
        ],
    )

    result = read_profile_prompts(tmp_path, "uniq/shorts_ru")
    view = get_profile_view(
        tmp_path,
        "uniq/shorts_ru",
        output_dir=tmp_path / "generated",
        global_config=GeneratorConfig(target=20, refill_at=2),
    )

    qa = result.roles["qa"]
    assert [card.id for card in qa.cards] == ["jade", "judge_on"]
    assert qa.count == 2
    assert qa.note == "QC копии"
    assert view.prompt_summary == "QA 2"
    assert view.facts[-2].value == "текст 0 · QA 2"


def test_qa_count_matches_explicit_library_cards_and_custom_checks(tmp_path: Path) -> None:
    directory = make_uniq_profile(
        tmp_path,
        checks=[
            {
                "id": "judge_profile",
                "kind": "llm",
                "stage": "qc",
                "rubric": "Оцени качество копии.",
            }
        ],
    )
    (directory / "prompts.yaml").write_text(
        yaml.safe_dump(
            {
                "qa": [
                    {"id": "first", "title": "Первая", "body": "Первая рубрика."},
                    {"id": "second", "title": "Вторая", "body": "Вторая рубрика."},
                ]
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    result = read_profile_prompts(tmp_path, "uniq/shorts_ru")
    view = get_profile_view(
        tmp_path,
        "uniq/shorts_ru",
        output_dir=tmp_path / "generated",
        global_config=GeneratorConfig(target=20, refill_at=2),
    )

    assert [card.id for card in result.roles["qa"].cards] == [
        "first",
        "second",
        "judge_profile",
    ]
    assert result.roles["qa"].count == 3
    assert view.prompt_summary == "QA 3"
    assert view.facts[-2].value == "текст 0 · QA 3"
