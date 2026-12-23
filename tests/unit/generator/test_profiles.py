"""Profile loading: required files, shared workflow and pre-rent checks."""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.unit.generator.helpers import (
    fixture_profile,
    make_profile,
    make_programmatic_profile,
    make_uniq_profile,
)

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.generator.jade import FLOORS, JadeSettings
from content_factory.schemas.generator.pipeline import ArtifactKind, Layer
from content_factory.services.generator.profiles import (
    _alpha,
    _bool_or,
    _float_or,
    _optional_int,
    _optional_number,
    _optional_str,
    _profile_name,
    build_prompt,
    load_profile,
    load_uniq_profile,
    parse_names,
    profile_dir,
    prompt_template,
    text_prompt,
)
from content_factory.services.production.recipe import read_recipe

_DELETE = object()


def _rewrite(root: Path, **changes: Any) -> None:
    path = root / "dating" / "profile_2" / "profile.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    for key, value in changes.items():
        if value is _DELETE:
            data.pop(key, None)
        else:
            data[key] = value
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")


def test_profile_uses_shared_workflow_and_shared_font(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")

    assert profile.name == "dating/profile_2"
    assert profile.language == "ru"
    assert profile.niche == "dating"
    assert len(profile.looks) == 3
    assert profile.workflow["5"]["inputs"]["width"] == 1
    assert profile.font.name == "arialbd.ttf"
    assert profile.audio_tracks[0].name == "neutral_1.mp3"
    assert profile.negative_prompt == "blurry, low quality"
    assert profile.text_model is None


def test_profile_reads_its_own_text_model(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles", extra={"text_model": "ergo"})

    assert profile.text_model == "ergo"


def test_profile_workflow_overrides_shared_one(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, workflow=True)
    local = root / "dating" / "profile_2" / "workflow.json"
    payload = local.read_text(encoding="utf-8").replace('"width": 1', '"width": 777')
    local.write_text(payload, encoding="utf-8")

    profile = load_profile("dating/profile_2", root)

    assert profile.workflow["5"]["inputs"]["width"] == 777


def test_short_profile_name_is_rejected_when_ambiguous(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, "dating/profile_2")
    make_profile(root, "other/profile_2")

    with pytest.raises(ProfileError, match="неоднозначно"):
        profile_dir("profile_2", root)


def test_missing_shared_workflow_fails_before_rent(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root)
    (root / "_shared" / "workflows" / "video_gen_workflow.json").unlink()

    with pytest.raises(ProfileError, match="workflow"):
        load_profile("dating/profile_2", root)


def test_missing_music_fails_before_rent(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root)
    (root / "dating" / "profile_2" / "audio" / "neutral_1.mp3").unlink()

    with pytest.raises(ProfileError, match="mp3"):
        load_profile("dating/profile_2", root)


def test_unsupported_renderer_fails_before_rent(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, renderer="dossier")

    with pytest.raises(ProfileError, match="renderer"):
        load_profile("dating/profile_2", root)


@pytest.mark.parametrize(
    ("width", "height"),
    [(8193, 960), (960, 8193), (8192, 2049)],
)
def test_oversized_photo_fails_before_rent(tmp_path: Path, width: int, height: int) -> None:
    root = tmp_path / "profiles"
    make_profile(root, width=width, height=height)

    with pytest.raises(ProfileError, match="размер"):
        load_profile("dating/profile_2", root)


def test_photo_size_at_the_limit_is_accepted(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, width=8192, height=2048)

    assert load_profile("dating/profile_2", root).width == 8192


def test_jade_gate_is_off_by_default_and_opt_in(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, name="dating/profile_2")
    make_profile(root, name="psychology/profile_9", extra={"jade": True, "niche": "psychology"})
    make_profile(root, name="dating/profile_3", extra={"jade": {}})

    assert load_profile("dating/profile_2", root).jade is None
    assert load_profile("psychology/profile_9", root).jade == JadeSettings()
    assert load_profile("dating/profile_3", root).jade == JadeSettings()


def test_jade_false_disables_the_gate(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, extra={"jade": False})

    assert load_profile("dating/profile_2", root).jade is None


def test_jade_mapping_reads_every_override(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(
        root,
        extra={
            "jade": {
                "rubric": "jade_rubric.txt",
                "pass_score": 85,
                "floors": {"hook": 7},
                "model": " clef:27b ",
            }
        },
    )
    directory = root / "dating" / "profile_2"
    (directory / "jade_rubric.txt").write_text("Оцени по своим правилам.\n", encoding="utf-8")

    settings = load_profile("dating/profile_2", root).jade

    assert settings is not None
    assert settings.rubric == "Оцени по своим правилам."
    assert settings.pass_score == 85
    assert settings.floors == {**FLOORS, "hook": 7}
    assert settings.model == "clef:27b"


def test_jade_rubric_null_keeps_the_builtin_text(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, extra={"jade": {"rubric": None}})

    settings = load_profile("dating/profile_2", root).jade

    assert settings is not None
    assert settings.rubric is None


def test_jade_floors_and_threshold_accept_their_bounds(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, extra={"jade": {"pass_score": 0, "floors": {"hook": 0}}})
    make_profile(
        root,
        name="dating/profile_3",
        extra={"jade": {"pass_score": 100, "floors": {"hook": 10}}},
    )

    low = load_profile("dating/profile_2", root).jade
    high = load_profile("dating/profile_3", root).jade

    assert low is not None and low.pass_score == 0 and low.floors["hook"] == 0
    assert high is not None and high.pass_score == 100 and high.floors["hook"] == 10


def test_jade_mapping_without_overrides_uses_defaults(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, extra={"jade": {"floors": {}}})

    settings = load_profile("dating/profile_2", root).jade

    assert settings == JadeSettings()


def test_invalid_jade_flag_fails_before_rent(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, extra={"jade": "yes"})

    with pytest.raises(ProfileError, match="jade"):
        load_profile("dating/profile_2", root)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({"rubric": "missing.txt"}, "нет файла"),
        ({"rubric": "/tmp/rubric.txt"}, "относительно"),
        ({"rubric": "../rubric.txt"}, "относительно"),
        ({"rubric": 5}, "именем файла"),
        ({"pass_score": True}, "pass_score"),
        ({"pass_score": 101}, "pass_score"),
        ({"pass_score": -1}, "pass_score"),
        ({"pass_score": 85.5}, "pass_score"),
        ({"floors": []}, "floors"),
        ({"floors": {"unknown": 5}}, "неизвестный критерий"),
        ({"floors": {"hook": True}}, "floors.hook"),
        ({"floors": {"hook": 11}}, "floors.hook"),
        ({"floors": {"hook": -1}}, "floors.hook"),
        ({"model": ""}, "model"),
        ({"model": "   "}, "model"),
        ({"model": 27}, "model"),
        ({"unknown": 1}, "неизвестные ключи"),
    ],
)
def test_bad_jade_overrides_fail_before_rent(
    tmp_path: Path, value: dict[str, object], message: str
) -> None:
    root = tmp_path / "profiles"
    make_profile(root, extra={"jade": value})

    with pytest.raises(ProfileError, match=message):
        load_profile("dating/profile_2", root)


@pytest.mark.parametrize("content", ["", " \n"])
def test_blank_jade_rubric_fails_before_rent(tmp_path: Path, content: str) -> None:
    root = tmp_path / "profiles"
    make_profile(root, extra={"jade": {"rubric": "jade_rubric.txt"}})
    (root / "dating" / "profile_2" / "jade_rubric.txt").write_text(content, encoding="utf-8")

    with pytest.raises(ProfileError, match="пустая рубрика"):
        load_profile("dating/profile_2", root)


def test_jade_rubric_symlink_outside_the_profile_fails_before_rent(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, extra={"jade": {"rubric": "jade_rubric.txt"}})
    outside = tmp_path / "outside.txt"
    outside.write_text("чужая рубрика", encoding="utf-8")
    (root / "dating" / "profile_2" / "jade_rubric.txt").symlink_to(outside)

    with pytest.raises(ProfileError, match="каталог профиля"):
        load_profile("dating/profile_2", root)


def test_jade_true_does_not_require_a_rubric_file(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, extra={"jade": True})

    assert load_profile("dating/profile_2", root).jade == JadeSettings()


def test_empty_niche_falls_back_to_the_profile_category(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, extra={"niche": ""})

    assert load_profile("dating/profile_2", root).niche == "dating"


@pytest.mark.parametrize("niche", ["../generated", "/tmp/x", "Dating", "dating/ru"])
def test_invalid_niche_fails_before_rent(tmp_path: Path, niche: str) -> None:
    root = tmp_path / "profiles"
    make_profile(root, extra={"niche": niche})

    with pytest.raises(ProfileError, match="ниша"):
        load_profile("dating/profile_2", root)


@pytest.mark.parametrize("language", ["RU", "ru/../x", "r"])
def test_invalid_language_fails_before_rent(tmp_path: Path, language: str) -> None:
    root = tmp_path / "profiles"
    make_profile(root, extra={"language": language})

    with pytest.raises(ProfileError, match="язык"):
        load_profile("dating/profile_2", root)


def test_prompt_placeholders_and_spin_are_filled(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    profile = fixture_profile(root)
    look = profile.looks[0]

    prompt = build_prompt(profile, look, random.Random(1))

    assert "{age}" not in prompt
    assert "{age_text}" not in prompt
    assert "dark brown" in prompt
    assert ("day" in prompt) != ("evening" in prompt)
    assert prompt_template(profile).startswith("A {age}")
    assert text_prompt(profile) == "Сгенерируй текст карточки."


def test_profile_dir_resolves_short_unique_names(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root)

    assert profile_dir("dating/profile_2", root) == root / "dating" / "profile_2"
    assert profile_dir("profile_2", root) == root / "dating" / "profile_2"

    with pytest.raises(ProfileError, match="пустое имя"):
        profile_dir("  ", root)

    with pytest.raises(ProfileError, match="не найден"):
        profile_dir("dating/absent", root)

    with pytest.raises(ProfileError, match="не найден"):
        profile_dir("absent", root)


def test_missing_and_broken_profile_yaml_are_reported(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root)
    config = root / "dating" / "profile_2" / "profile.yaml"

    config.unlink()
    with pytest.raises(ProfileError, match="нет profile.yaml"):
        load_profile("dating/profile_2", root)

    config.write_text("a: [", encoding="utf-8")
    with pytest.raises(ProfileError, match="не удалось прочитать"):
        load_profile("dating/profile_2", root)

    config.write_text("- just\n- a list\n", encoding="utf-8")
    with pytest.raises(ProfileError, match="должен быть словарём"):
        load_profile("dating/profile_2", root)


def test_missing_required_keys_are_reported(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root)
    _rewrite(root, gpu=_DELETE)

    with pytest.raises(ProfileError, match="обязательных ключей"):
        load_profile("dating/profile_2", root)


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("image", "  ", "пустой ключ"),
        ("count", "many", "должен быть числом"),
        ("count", 0, "больше нуля"),
        ("frames_jitter", -1, "отрицательным"),
        ("max_cost", "free", "должен быть числом"),
        ("max_cost", 0, "больше нуля"),
        ("inet_up_cost", -0.1, "отрицательным"),
        ("cfg", "high", "должен быть числом"),
        ("block2_y", "top", "ожидалось число"),
        ("block2_y", float("inf"), "конечное число"),
        ("size", float("nan"), "конечным числом"),
        ("block2_alpha", "wide", "целое число"),
        ("text_bg_alpha", "opaque", "непрозрачность"),
    ],
)
def test_invalid_profile_values_fail_before_rent(
    tmp_path: Path, key: str, value: object, message: str
) -> None:
    root = tmp_path / "profiles"
    make_profile(root)
    _rewrite(root, **{key: value})

    with pytest.raises(ProfileError, match=message):
        load_profile("dating/profile_2", root)


def test_prompt_files_are_required_and_not_empty(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root)
    profile = load_profile("dating/profile_2", root)
    directory = root / "dating" / "profile_2"

    (directory / "prompt_template.txt").unlink()
    legacy = directory / "video_prompt.txt"
    legacy.write_text("legacy prompt", encoding="utf-8")
    assert prompt_template(load_profile("dating/profile_2", root)) == "legacy prompt"

    legacy.write_text("  ", encoding="utf-8")
    with pytest.raises(ProfileError, match="пустой промпт"):
        prompt_template(profile)

    legacy.unlink()
    with pytest.raises(ProfileError, match="prompt_template"):
        prompt_template(profile)

    (directory / "text_prompt.txt").unlink()
    with pytest.raises(ProfileError, match="нет text_prompt.txt"):
        text_prompt(profile)

    (directory / "text_prompt.txt").write_text("  ", encoding="utf-8")
    with pytest.raises(ProfileError, match="пустой text_prompt.txt"):
        text_prompt(profile)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (None, "нет looks.yaml"),
        ("looks: [", "не удалось прочитать"),
        ("looks: []", "не содержит карточек"),
        ("looks:\n  - just-a-string\n", "должна быть словарём"),
        ("looks:\n  - age: 30\n", "нет id"),
        ("looks:\n  - id: same\n  - id: same\n", "повтор id"),
    ],
)
def test_broken_looks_are_reported(tmp_path: Path, content: str | None, message: str) -> None:
    root = tmp_path / "profiles"
    make_profile(root)
    path = root / "dating" / "profile_2" / "looks.yaml"
    if content is None:
        path.unlink()
    else:
        path.write_text(content, encoding="utf-8")

    with pytest.raises(ProfileError, match=message):
        load_profile("dating/profile_2", root)


def test_audio_can_be_disabled_and_profile_font_wins(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, audio=False)
    directory = root / "dating" / "profile_2"
    local_font = directory / "fonts" / "custom.ttf"
    local_font.parent.mkdir()
    local_font.write_bytes(b"font")
    _rewrite(root, audio=False, font="custom.ttf")

    profile = load_profile("dating/profile_2", root)

    assert profile.audio_tracks == ()
    assert profile.font == local_font.resolve()


@pytest.mark.parametrize("audio_dir", ["audio_approved", "assets/music"])
def test_audio_dir_from_profile_is_used(tmp_path: Path, audio_dir: str) -> None:
    root = tmp_path / "profiles"
    make_profile(root, audio_dir=audio_dir)
    track = root / "dating" / "profile_2" / audio_dir / "neutral_1.mp3"

    profile = load_profile("dating/profile_2", root)

    assert profile.audio_tracks == (track,)


def test_audio_disabled_ignores_audio_dir(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, audio=False, audio_dir="audio_approved")
    approved = root / "dating" / "profile_2" / "audio_approved"
    approved.mkdir()
    (approved / "neutral_1.mp3").write_bytes(b"music")

    profile = load_profile("dating/profile_2", root)

    assert profile.audio_tracks == ()


def test_audio_without_audio_dir_keeps_default_folder(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root, audio=False, extra={"audio": True})
    approved = root / "dating" / "profile_2" / "audio_approved"
    approved.mkdir()
    (approved / "neutral_1.mp3").write_bytes(b"music")

    with pytest.raises(ProfileError, match="audio включён"):
        load_profile("dating/profile_2", root)


def test_broken_workflow_json_is_reported(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root)
    path = root / "dating" / "profile_2" / "workflow.json"
    path.write_text("not json", encoding="utf-8")

    with pytest.raises(ProfileError, match="не удалось прочитать workflow"):
        load_profile("dating/profile_2", root)

    path.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(ProfileError, match="JSON-объектом"):
        load_profile("dating/profile_2", root)


def test_optional_profile_values_are_normalized(tmp_path: Path) -> None:
    assert _optional_str(None) is None
    assert _optional_str("  ") is None
    assert _optional_str(" x ") == "x"
    assert _optional_int(None) is None
    assert _optional_int("5") == 5
    assert _optional_number(None) is None
    assert _optional_number("1.5") == 1.5
    assert _alpha(None) == 255
    assert _alpha("300") == 255
    assert _alpha("-1") == 0
    assert _float_or(None, 0.5, "size") == 0.5
    assert _float_or("0.25", 0.5, "size") == 0.25
    assert _bool_or(None, False, "hug_text") is False
    assert _bool_or(True, False, "hug_text") is True
    assert _profile_name(tmp_path / "outside", tmp_path / "root") == "outside"

    with pytest.raises(ProfileError, match="ожидалось число"):
        _optional_number("x")

    with pytest.raises(ProfileError, match="size должен быть числом"):
        _float_or("wide", 0.06, "size")

    with pytest.raises(ProfileError, match="size должен быть конечным"):
        _float_or(float("nan"), 0.06, "size")

    with pytest.raises(ProfileError, match="конечное число"):
        _optional_number(float("inf"))

    with pytest.raises(ProfileError, match="целое число"):
        _optional_int("wide")

    with pytest.raises(ProfileError, match="hug_text"):
        _bool_or("false", False, "hug_text")

    with pytest.raises(ProfileError, match="непрозрачность"):
        _alpha("x")


def test_overlay_hug_options_are_read(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles", hug_text=True, max_text_width=0.7)

    assert profile.style.hug_text is True
    assert profile.style.max_text_width == 0.7


def test_overlay_card_options_default_to_the_old_look(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")

    assert profile.style.card_width is None
    assert profile.style.text_pad_x == 0.04
    assert profile.style.cta_scale == 1.0
    assert profile.style.cta_divider is False
    assert profile.style.merge_blocks is False
    assert profile.style.keep_lines is False


def test_overlay_footer_defaults_to_off(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")

    assert profile.style.footer_text is None
    assert profile.style.footer_note is None
    assert profile.footer_font is None
    assert profile.style.footer_alpha == 170
    assert profile.style.footer_size == 0.026
    assert profile.style.footer_gap == 0.014


def test_overlay_footer_options_are_read(tmp_path: Path) -> None:
    profile = fixture_profile(
        tmp_path / "profiles",
        extra={
            "footer_text": "БОЛЬШЕ — В ТЕЛЕГРАМ-КАНАЛЕ",
            "footer_note": "ССЫЛКА — В ПРОФИЛЕ",
            "footer_font": "arialbd.ttf",
            "footer_size": 0.03,
            "footer_color": "#FFF8EF",
            "footer_alpha": 120,
            "footer_gap": 0.02,
            "footer_accent": "#B3122E",
        },
    )

    assert profile.style.footer_text == "БОЛЬШЕ — В ТЕЛЕГРАМ-КАНАЛЕ"
    assert profile.style.footer_note == "ССЫЛКА — В ПРОФИЛЕ"
    assert profile.footer_font is not None
    assert profile.footer_font.name == "arialbd.ttf"
    assert profile.style.footer_size == 0.03
    assert profile.style.footer_color == "#FFF8EF"
    assert profile.style.footer_alpha == 120
    assert profile.style.footer_gap == 0.02
    assert profile.style.footer_accent == "#B3122E"


@pytest.mark.parametrize("value", [0.009, 0.061, "wide"])
def test_bad_footer_size_fails_before_rent(tmp_path: Path, value: object) -> None:
    make_profile(
        tmp_path / "profiles",
        extra={"footer_text": "БОЛЬШЕ", "footer_size": value},
    )

    with pytest.raises(ProfileError, match="footer_size"):
        load_profile("dating/profile_2", tmp_path / "profiles")


def test_overlay_card_options_are_read(tmp_path: Path) -> None:
    profile = fixture_profile(
        tmp_path / "profiles",
        extra={
            "card_width": 0.6,
            "text_pad_x": 0.02,
            "cta_scale": 1.5,
            "cta_divider": True,
            "merge_blocks": True,
            "keep_lines": True,
        },
    )

    assert profile.style.card_width == 0.6
    assert profile.style.text_pad_x == 0.02
    assert profile.style.cta_scale == 1.5
    assert profile.style.cta_divider is True
    assert profile.style.merge_blocks is True
    assert profile.style.keep_lines is True


@pytest.mark.parametrize("value", [0.2, 0.9])
def test_card_width_bounds_are_accepted(tmp_path: Path, value: float) -> None:
    profile = fixture_profile(tmp_path / "profiles", extra={"card_width": value})

    assert profile.style.card_width == value


@pytest.mark.parametrize("value", [0.19, 0.91, 1.5, "wide"])
def test_bad_card_width_fails_before_rent(tmp_path: Path, value: object) -> None:
    make_profile(tmp_path / "profiles", extra={"card_width": value})

    with pytest.raises(ProfileError, match="card_width"):
        load_profile("dating/profile_2", tmp_path / "profiles")


@pytest.mark.parametrize("value", [0.01, 0.10])
def test_text_pad_x_bounds_are_accepted(tmp_path: Path, value: float) -> None:
    profile = fixture_profile(tmp_path / "profiles", extra={"text_pad_x": value})

    assert profile.style.text_pad_x == value


@pytest.mark.parametrize("value", [0.009, 0.11, "wide"])
def test_bad_text_pad_x_fails_before_rent(tmp_path: Path, value: object) -> None:
    make_profile(tmp_path / "profiles", extra={"text_pad_x": value})

    with pytest.raises(ProfileError, match="text_pad_x"):
        load_profile("dating/profile_2", tmp_path / "profiles")


@pytest.mark.parametrize("value", [0.8, 2.0])
def test_cta_scale_bounds_are_accepted(tmp_path: Path, value: float) -> None:
    profile = fixture_profile(tmp_path / "profiles", extra={"cta_scale": value})

    assert profile.style.cta_scale == value


@pytest.mark.parametrize("value", [0.79, 2.01, "big"])
def test_bad_cta_scale_fails_before_rent(tmp_path: Path, value: object) -> None:
    make_profile(tmp_path / "profiles", extra={"cta_scale": value})

    with pytest.raises(ProfileError, match="cta_scale"):
        load_profile("dating/profile_2", tmp_path / "profiles")


def test_hug_text_conflicts_with_card_width(tmp_path: Path) -> None:
    fixture_profile(tmp_path / "profiles")
    _rewrite(tmp_path / "profiles", hug_text=True, card_width=0.6)

    with pytest.raises(ProfileError, match="card_width"):
        load_profile("dating/profile_2", tmp_path / "profiles")


def test_text_width_defaults_to_the_full_card_limit(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")

    assert profile.style.max_text_width == 0.86


@pytest.mark.parametrize("value", [0.2, 0.9])
def test_text_width_bounds_are_accepted(tmp_path: Path, value: float) -> None:
    profile = fixture_profile(tmp_path / "profiles", max_text_width=value)

    assert profile.style.max_text_width == value


@pytest.mark.parametrize("value", [0.19, 0.91, 1.5, "wide"])
def test_bad_text_width_fails_before_rent(tmp_path: Path, value: object) -> None:
    make_profile(tmp_path / "profiles", max_text_width=value)

    with pytest.raises(ProfileError, match="max_text_width"):
        load_profile("dating/profile_2", tmp_path / "profiles")


@pytest.mark.parametrize("value", [-0.1, 1.1])
def test_bad_gap_fails_before_rent(tmp_path: Path, value: float) -> None:
    fixture_profile(tmp_path / "profiles")
    _rewrite(tmp_path / "profiles", gap=value)

    with pytest.raises(ProfileError, match="gap"):
        load_profile("dating/profile_2", tmp_path / "profiles")


@pytest.mark.parametrize("key", ["hug_text", "cta_divider", "merge_blocks", "keep_lines"])
def test_card_flags_must_be_boolean(tmp_path: Path, key: str) -> None:
    fixture_profile(tmp_path / "profiles")
    _rewrite(tmp_path / "profiles", **{key: "false"})

    with pytest.raises(ProfileError, match=key):
        load_profile("dating/profile_2", tmp_path / "profiles")


def test_recipe_defaults_to_the_old_vast_layer(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")

    assert profile.production == (Layer("vast", "vast", (), ArtifactKind.VIDEO, ("clef", "mp4")),)


def test_recipe_keeps_the_declared_qa_order(tmp_path: Path) -> None:
    profile = fixture_profile(
        tmp_path / "profiles",
        extra={
            "production": [
                {"producer": "vast", "type": "video", "qa": ["clef", "mp4"]},
            ]
        },
    )

    layer = profile.production[0]
    assert layer.producer == "vast"
    assert layer.output is ArtifactKind.VIDEO
    assert layer.checks == ("clef", "mp4")


def test_recipe_step_defaults_to_video_and_both_checks(tmp_path: Path) -> None:
    profile = fixture_profile(
        tmp_path / "profiles",
        extra={"production": [{"producer": "vast"}]},
    )

    layer = profile.production[0]
    assert layer.output is ArtifactKind.VIDEO
    assert layer.checks == ("clef", "mp4")


def test_programmatic_recipe_builds_one_layer(tmp_path: Path) -> None:
    make_programmatic_profile(tmp_path / "profiles", pipeline=["generation", "assembly"])
    profile = load_profile("script/shorts_ru", tmp_path / "profiles")

    assert profile.production == (Layer("script", "script", (), ArtifactKind.VIDEO, ("mp4",)),)
    assert all(layer.inputs == () for layer in profile.production)


def test_programmatic_script_profile_needs_no_prompt_template(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    directory = make_programmatic_profile(
        root,
        pipeline=["generation", "assembly"],
        audio=False,
    )
    (directory / "prompt_template.txt").unlink()
    (directory / "text_prompt.txt").unlink()

    profile = load_profile("script/shorts_ru", root)

    assert profile.production[0].producer == "script"
    assert profile.font is None
    assert profile.looks


def test_photo_recipe_defaults_to_the_image_check(tmp_path: Path) -> None:
    make_profile(
        tmp_path / "profiles",
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo"}],
    )

    profile = load_profile("dating/profile_2", tmp_path / "profiles")

    assert profile.production == (Layer("card", "card", (), ArtifactKind.PHOTO, ("image",)),)


def test_photo_recipe_accepts_the_image_check_explicitly(tmp_path: Path) -> None:
    make_profile(
        tmp_path / "profiles",
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo", "qa": ["image"]}],
    )

    profile = load_profile("dating/profile_2", tmp_path / "profiles")

    assert profile.production[0].checks == ("image",)


@pytest.mark.parametrize(
    ("profile_type", "method", "step"),
    [
        ("shorts", "generation", {"producer": "vast", "type": "video", "qa": ["image"]}),
        (
            "posts",
            "programmatic",
            {"producer": "card", "type": "photo", "qa": ["mp4"]},
        ),
        (
            "posts",
            "programmatic",
            {"producer": "card", "type": "photo", "qa": ["clef"]},
        ),
    ],
)
def test_recipe_rejects_checks_of_another_type(
    tmp_path: Path,
    profile_type: str,
    method: str,
    step: dict[str, Any],
) -> None:
    make_profile(
        tmp_path / "profiles",
        profile_type=profile_type,
        method=method,
        pipeline=["generation", "text", "assembly"]
        if profile_type == "posts"
        else ["generation", "assembly"],
        production=[step],
    )

    with pytest.raises(ProfileError, match="не подходит"):
        load_profile("dating/profile_2", tmp_path / "profiles")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"profile_type": _DELETE}, "profile_type"),
        ({"profile_type": "video"}, "profile_type"),
        ({"profile_type": "shorts+posts"}, "profile_type"),
        ({"method": _DELETE}, "method"),
        ({"method": "manual"}, "method"),
        ({"method": "generation+uniqueization"}, "method"),
        ({"pipeline": _DELETE}, "pipeline"),
        ({"pipeline": []}, "pipeline"),
        ({"pipeline": ["generation", "render", "assembly"]}, "неизвестный блок"),
        ({"pipeline": ["generation", "generation", "assembly"]}, "повтор блока"),
        ({"pipeline": ["assembly", "generation"]}, "недопустимый pipeline"),
        ({"pipeline": ["generation", "uniq", "assembly"]}, "недопустимый pipeline"),
        ({"pipeline": ["generation", "text", "assembly", "qc"]}, "недопустимый pipeline"),
        (
            {
                "profile_type": "posts",
                "method": "generation",
                "pipeline": ["generation", "assembly"],
            },
            "не поддержано",
        ),
    ],
)
def test_loader_rejects_a_broken_identity_or_pipeline(
    tmp_path: Path,
    changes: dict[str, Any],
    message: str,
) -> None:
    make_profile(tmp_path / "profiles")
    _rewrite(tmp_path / "profiles", **changes)

    with pytest.raises(ProfileError, match=message):
        load_profile("dating/profile_2", tmp_path / "profiles")


def test_old_media_qa_name_is_an_unknown_check(tmp_path: Path) -> None:
    make_profile(
        tmp_path / "profiles",
        extra={"production": [{"producer": "vast", "qa": ["media"]}]},
    )

    with pytest.raises(ProfileError, match="неизвестная QA-проверка 'media'"):
        load_profile("dating/profile_2", tmp_path / "profiles")


def test_profile_names_are_split_without_blanks_or_repeats() -> None:
    assert parse_names(" dating/profile_2, dating/profile_1,dating/profile_2 ") == [
        "dating/profile_2",
        "dating/profile_1",
    ]

    with pytest.raises(ProfileError, match="ни один профиль"):
        parse_names(" , ")


@pytest.mark.parametrize(
    ("production", "message"),
    [
        ([], "непустым списком"),
        ({"producer": "vast"}, "непустым списком"),
        (["vast"], "должен быть словарём"),
        ([{}], "нет producer"),
        ([{"producer": "unknown"}], "неизвестный producer"),
        ([{"producer": "vast"}, {"producer": "vast"}], "повтор producer"),
        ([{"producer": "vast", "qa": []}], "непустым списком"),
        ([{"producer": "vast", "qa": ["mp4", "mp4"]}], "повтор QA"),
        ([{"producer": "vast", "qa": ["unknown"]}], "неизвестная QA"),
        ([{"producer": "vast", "type": "photo"}], "не совпадает"),
        ([{"producer": "vast", "type": "audio"}], "неизвестный type"),
    ],
)
def test_broken_recipe_fails_before_rent(tmp_path: Path, production: object, message: str) -> None:
    make_profile(tmp_path / "profiles", extra={"production": production})

    with pytest.raises(ProfileError, match=message):
        load_profile("dating/profile_2", tmp_path / "profiles")


def test_looks_have_no_prompt_override_by_default(tmp_path: Path) -> None:
    profile = fixture_profile(tmp_path / "profiles")

    assert all(look.prompt is None for look in profile.looks)


def test_look_overrides_are_loaded_and_used_verbatim(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    fixture_profile(root)
    directory = root / "dating" / "profile_2"
    (directory / "look_overrides.yaml").write_text(
        "prompts:\n  c01: 'custom {age} {day|evening}'\n",
        encoding="utf-8",
    )

    profile = load_profile("dating/profile_2", root)
    look = profile.looks[0]

    assert look.prompt == "custom {age} {day|evening}"
    assert build_prompt(profile, look, random.Random(0)) == "custom {age} {day|evening}"
    assert profile.looks[1].prompt is None


def test_override_of_an_unknown_card_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root)
    (root / "dating" / "profile_2" / "look_overrides.yaml").write_text(
        "prompts:\n  c99: missing\n",
        encoding="utf-8",
    )

    with pytest.raises(ProfileError, match="c99"):
        load_profile("dating/profile_2", root)


def test_broken_look_overrides_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(root)
    (root / "dating" / "profile_2" / "look_overrides.yaml").write_text(
        "prompts: [",
        encoding="utf-8",
    )

    with pytest.raises(ProfileError, match="overrides"):
        load_profile("dating/profile_2", root)


def test_profile_reads_declarative_checks_with_inline_and_file_prompts(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(
        root,
        extra={
            "checks": [
                {
                    "id": "clef_profile",
                    "kind": "clef",
                    "enabled": True,
                    "stage": "qc",
                    "questions": {"glitch": "видны артефакты кадра"},
                    "thresholds": {"glitch": 0.4},
                    "frames": 4,
                    "attempts": 2,
                    "timeout_seconds": 15,
                    "model": "clef-custom",
                }
            ]
        },
    )
    directory = root / "dating" / "profile_2"
    (directory / "llm_rubric.md").write_text("Оцени качество копии.", encoding="utf-8")
    data = yaml.safe_load((directory / "profile.yaml").read_text(encoding="utf-8"))
    data["checks"].append(
        {
            "id": "llm_profile",
            "kind": "llm",
            "stage": "qc",
            "enabled": True,
            "rubric": "llm_rubric.md",
            "criteria": {"clarity": "кадр читается", "branding": "нет чужих логотипов"},
            "floors": {"branding": 7},
            "pass_score": 75,
        }
    )
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True), encoding="utf-8"
    )

    profile = load_profile("dating/profile_2", root)

    clef, llm = profile.checks
    assert clef.kind == "clef" and clef.stage == "qc"
    assert dict(clef.questions) == {"glitch": "видны артефакты кадра"}
    assert dict(clef.thresholds) == {"glitch": 0.4}
    assert clef.param_frames == 4 and clef.param_attempts == 2
    assert clef.param_timeout == 15.0 and clef.model == "clef-custom"
    assert llm.rubric == "Оцени качество копии."
    assert llm.rubric_link == "llm_rubric.md"
    assert set(llm.criteria) == {"clarity", "branding"}
    assert llm.floors == {"branding": 7} and llm.pass_score == 75


def test_profile_check_inline_texts_with_slashes_stay_inline(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(
        root,
        extra={
            "checks": [
                {
                    "id": "llm_inline",
                    "kind": "llm",
                    "stage": "qc",
                    "prompt": "Оцени по шкале 0/10",
                    "rubric": "Оценка 0/10",
                    "questions": "blur: да/нет",
                    "criteria": "clarity: да/нет",
                }
            ]
        },
    )

    profile = load_profile("dating/profile_2", root)
    check = profile.checks[0]

    assert check.prompt == "Оцени по шкале 0/10"
    assert check.rubric == "Оценка 0/10"
    assert check.prompt_link == "profile.yaml#checks.llm_inline.prompt"
    assert check.rubric_link == "profile.yaml#checks.llm_inline.rubric"
    assert check.questions_link == "profile.yaml#checks.llm_inline.questions"
    assert dict(check.questions) == {"blur": "да/нет"}
    assert check.criteria == ("clarity",)
    assert check.criteria_link == "profile.yaml#checks.llm_inline.criteria"
    assert check.criteria_link in check.prompt_links
    assert dict(check.criteria_prompts) == {"clarity": "да/нет"}


def test_profile_check_inline_texts_ending_with_suffix_stay_inline(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(
        root,
        extra={
            "checks": [
                {
                    "id": "llm_inline",
                    "kind": "llm",
                    "stage": "qc",
                    "prompt": "Следуй правилам из rubric.md",
                    "rubric": "Верни ответ в формате .json",
                    "criteria": "clarity: оцени по criteria.md",
                }
            ]
        },
    )

    profile = load_profile("dating/profile_2", root)
    check = profile.checks[0]

    assert check.prompt == "Следуй правилам из rubric.md"
    assert check.prompt_link == "profile.yaml#checks.llm_inline.prompt"
    assert check.rubric == "Верни ответ в формате .json"
    assert check.rubric_link == "profile.yaml#checks.llm_inline.rubric"
    assert check.criteria == ("clarity",)
    assert check.criteria_link == "profile.yaml#checks.llm_inline.criteria"
    assert dict(check.criteria_prompts) == {"clarity": "оцени по criteria.md"}


def test_profile_check_suffix_path_is_loaded_or_rejected_when_missing(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(
        root,
        extra={
            "checks": [{"id": "llm_file", "kind": "llm", "stage": "qc", "rubric": "llm_rubric.md"}]
        },
    )
    directory = root / "dating" / "profile_2"
    (directory / "llm_rubric.md").write_text("РУБРИКА ИЗ ФАЙЛА", encoding="utf-8")

    profile = load_profile("dating/profile_2", root)

    assert profile.checks[0].rubric == "РУБРИКА ИЗ ФАЙЛА"
    assert profile.checks[0].rubric_link == "llm_rubric.md"

    missing_root = tmp_path / "missing_profiles"
    make_profile(
        missing_root,
        extra={
            "checks": [{"id": "llm_file", "kind": "llm", "stage": "qc", "rubric": "llm_rubric.md"}]
        },
    )
    with pytest.raises(ProfileError, match="нет файла rubric"):
        load_profile("dating/profile_2", missing_root)


def test_profile_check_existing_path_without_suffix_is_still_a_file(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(
        root,
        extra={
            "checks": [
                {
                    "id": "llm_file",
                    "kind": "llm",
                    "stage": "qc",
                    "rubric": "prompts/rubric",
                }
            ]
        },
    )
    directory = root / "dating" / "profile_2"
    (directory / "prompts").mkdir()
    (directory / "prompts" / "rubric").write_text("Текст из файла", encoding="utf-8")

    profile = load_profile("dating/profile_2", root)
    check = profile.checks[0]

    assert check.rubric == "Текст из файла"
    assert check.rubric_link == "prompts/rubric"


@pytest.mark.parametrize(
    ("checks", "message"),
    [
        ("bad", "списком"),
        ([{"id": "a", "kind": "unknown", "stage": "qc"}], "kind"),
        ([{"id": "a", "kind": "clef", "stage": "unknown"}], "этап"),
        ([{"id": "bad id", "kind": "clef", "stage": "qc"}], "id"),
        ([{"id": "a", "kind": "clef", "stage": "qc", "params": {"seed": 1}}], "движка"),
        ([{"id": "a", "kind": "clef", "stage": "qc", "thresholds": {"q": 1.5}}], "0..1"),
        ([{"id": "a", "kind": "clef", "stage": "qc", "thresholds": {"q": True}}], "0..1"),
        (
            [
                {"id": "a", "kind": "clef", "stage": "qc"},
                {"id": "a", "kind": "clef", "stage": "qc"},
            ],
            "повтор id",
        ),
        (
            [{"id": "uniq_qc", "kind": "deterministic", "enabled": False, "stage": "qc"}],
            "нельзя отключить",
        ),
        (
            [{"id": "unknown_det", "kind": "deterministic", "stage": "qc"}],
            "неизвестная детерминированная",
        ),
        (
            [{"id": "a", "kind": "llm", "stage": "qc", "floors": {"ghost": 5}}],
            "неизвестных критериев",
        ),
        (
            [
                {
                    "id": "a",
                    "kind": "clef",
                    "stage": "qc",
                    "questions": {"glitch": "видны артефакты"},
                    "thresholds": {"blur": 0.5},
                }
            ],
            "неизвестных вопросов",
        ),
        (
            [{"id": "a", "kind": "clef", "stage": "qc", "thresholds": {"ghost": 0.5}}],
            "неизвестных вопросов",
        ),
        (
            [
                {
                    "id": "check_declared",
                    "kind": "deterministic",
                    "stage": "qc",
                    "params": {"checks": []},
                }
            ],
            "непустым списком",
        ),
        (
            [
                {
                    "id": "check_declared",
                    "kind": "deterministic",
                    "stage": "qc",
                    "params": {"checks": ["ghost"]},
                }
            ],
            "неизвестная QA-проверка",
        ),
        (
            [
                {
                    "id": "check_declared",
                    "kind": "deterministic",
                    "stage": "qc",
                    "params": {"checks": ["mp4", "image"]},
                }
            ],
            "нет обработчика",
        ),
        (
            [
                {
                    "id": "mp4",
                    "kind": "deterministic",
                    "stage": "qc",
                    "params": {"expected_seconds": True},
                }
            ],
            "expected_seconds",
        ),
        (
            [
                {
                    "id": "mp4",
                    "kind": "deterministic",
                    "stage": "qc",
                    "params": {"width": 0},
                }
            ],
            "params.width",
        ),
        (
            [
                {
                    "id": "mp4",
                    "kind": "deterministic",
                    "stage": "qc",
                    "params": {"expect_audio": "yes"},
                }
            ],
            "expect_audio",
        ),
        ([{"id": "a", "kind": "clef", "stage": "qc", "unknown_key": 1}], "неизвестные ключи"),
        (
            [{"id": "a", "kind": "llm", "stage": "qc", "artifact": "audio"}],
            "artifact должен быть одним из",
        ),
        (
            [{"id": "a", "kind": "clef", "stage": "qc", "artifact": "video"}],
            "artifact допустим только для llm",
        ),
        (
            [{"id": "a", "kind": "llm", "stage": "qc", "params": {"artifact": "video"}}],
            "полем проверки",
        ),
        (
            [{"id": "a", "kind": "llm", "stage": "qc", "description": "sk-1234567890abcdef"}],
            "секрет",
        ),
        (
            [{"id": "a", "kind": "llm", "stage": "qc", "rubric": "Bearer abcdefgh12345678"}],
            "секрет",
        ),
        (
            [
                {
                    "id": "a",
                    "kind": "clef",
                    "stage": "qc",
                    "params": {"meta": {"token": "sk-1234567890abcdef"}},
                }
            ],
            "секрет",
        ),
        (
            [
                {
                    "id": "a",
                    "kind": "clef",
                    "stage": "qc",
                    "params": {"sk-1234567890abcdef": "value"},
                }
            ],
            "секрет",
        ),
        (
            [
                {
                    "id": "a",
                    "kind": "clef",
                    "stage": "qc",
                    "thresholds": {"sk-1234567890abcdef": 0.5},
                }
            ],
            "секрет",
        ),
        (
            [{"id": "a", "kind": "clef", "stage": "qc", "model": "sk-1234567890abcdef"}],
            "секрет",
        ),
        (
            [
                {
                    "id": "a",
                    "kind": "clef",
                    "stage": "qc",
                    "params": {"model": "sk-1234567890abcdef"},
                }
            ],
            "секрет",
        ),
    ],
)
def test_invalid_profile_checks_fail_before_rent(
    tmp_path: Path, checks: object, message: str
) -> None:
    make_profile(tmp_path / "profiles", extra={"checks": checks})

    with pytest.raises(ProfileError, match=message):
        load_profile("dating/profile_2", tmp_path / "profiles")


def test_uniq_profile_llm_artifact_contract_is_validated(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_uniq_profile(
        root,
        "uniq/card_qc",
        checks=[{"id": "judge", "kind": "llm", "stage": "qc", "artifact": "card"}],
    )
    with pytest.raises(ProfileError, match="нет артефакта card"):
        load_uniq_profile("uniq/card_qc", root)

    make_uniq_profile(
        root,
        "uniq/with_text",
        text=True,
        checks=[{"id": "judge", "kind": "llm", "stage": "qc"}],
    )
    with pytest.raises(ProfileError, match="шагом text"):
        load_uniq_profile("uniq/with_text", root)

    make_uniq_profile(
        root,
        "uniq/vision",
        checks=[{"id": "judge", "kind": "llm", "stage": "qc", "artifact": "video"}],
    )
    vision = load_uniq_profile("uniq/vision", root)
    assert vision.checks[0].artifact == "video"

    make_uniq_profile(
        root,
        "uniq/auto",
        checks=[{"id": "judge", "kind": "llm", "stage": "qc"}],
    )
    auto = load_uniq_profile("uniq/auto", root)
    assert auto.checks[0].artifact is None


def test_load_uniq_profile_keeps_legacy_engine_and_content_id(tmp_path: Path) -> None:
    """The legacy loader stays available for consumers until R37."""
    root = tmp_path / "profiles"
    make_uniq_profile(root, "uniq/shorts_ru")

    profile = load_uniq_profile("uniq/shorts_ru", root)

    assert profile.engine_profile == "uniq/segment-speed-v1"
    assert profile.content_id.configured is True
    assert profile.content_id.max_similarity == 0.5
    assert profile.content_id.max_copy_similarity == 0.5


def test_profile_check_accepts_known_non_qc_stage(tmp_path: Path) -> None:
    from content_factory.services.generator import profile_checks

    root = tmp_path / "profiles"
    make_profile(
        root,
        extra={
            "checks": [
                {
                    "id": "text_judge",
                    "kind": "llm",
                    "stage": "text",
                    "criteria": ("clarity",),
                },
                {
                    "id": "mp4",
                    "kind": "deterministic",
                    "stage": "assembly",
                    "params": {"expected_seconds": 5.0},
                },
            ]
        },
    )

    profile = load_profile("dating/profile_2", root)

    by_id = {check.id: check for check in profile.checks}
    assert by_id["text_judge"].stage == "text"
    assert by_id["mp4"].stage == "assembly"
    assert profile_checks.selected_checks(profile.checks, stages=frozenset({"qc", "uniq"})) == ()


@pytest.mark.parametrize(
    ("profile_kind", "method", "pipeline", "production"),
    [
        (
            "programmatic",
            "programmatic",
            ["generation", "assembly"],
            [{"producer": "script", "type": "video", "qa": ["mp4"]}],
        ),
        (
            "uniq",
            "uniqueization",
            ["uniq", "qc", "assembly"],
            None,
        ),
    ],
)
def test_profile_check_relative_question_and_criteria_files_load_without_directory(
    tmp_path: Path,
    profile_kind: str,
    method: str,
    pipeline: list[str],
    production: list[dict[str, Any]] | None,
) -> None:
    root = tmp_path / "profiles"
    checks = [
        {
            "id": "clef_file",
            "kind": "clef",
            "stage": "qc",
            "questions": "questions.yaml",
            "thresholds": {"glitch": 0.4},
        },
        {
            "id": "judge_file",
            "kind": "llm",
            "stage": "qc",
            "criteria": "criteria.yaml",
            "floors": {"clarity": 7},
        },
    ]
    if profile_kind == "uniq":
        directory = make_uniq_profile(root, "uniq/shorts_ru", checks=checks)
        name = "uniq/shorts_ru"
    else:
        directory = make_programmatic_profile(
            root,
            "script/shorts_ru",
            checks=checks,
            pipeline=pipeline,
            production=production,
        )
        name = "script/shorts_ru"
    (directory / "questions.yaml").write_text("glitch: видны артефакты\n", encoding="utf-8")
    (directory / "criteria.yaml").write_text("clarity: текст читается\n", encoding="utf-8")
    data = yaml.safe_load((directory / "profile.yaml").read_text(encoding="utf-8"))
    read_recipe(data, name)
    read_recipe(data, name, directory=directory)

    profile = load_uniq_profile(name, root) if profile_kind == "uniq" else load_profile(name, root)
    by_id = {check.id: check for check in profile.checks}
    assert dict(by_id["clef_file"].questions) == {"glitch": "видны артефакты"}
    assert by_id["clef_file"].questions_link == "questions.yaml"
    assert by_id["judge_file"].criteria == ("clarity",)
    assert by_id["judge_file"].criteria_link == "criteria.yaml"
    assert "criteria.yaml" in by_id["judge_file"].prompt_links
    assert method == profile.method.value and tuple(pipeline) == tuple(
        block.value for block in profile.pipeline
    )


def test_profile_check_declared_accepts_registered_recipe_names(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    make_profile(
        root,
        extra={
            "checks": [
                {
                    "id": "check_declared",
                    "kind": "deterministic",
                    "stage": "qc",
                    "params": {
                        "checks": ["clef", "mp4"],
                        "expected_seconds": 4.5,
                        "width": 512,
                        "height": 896,
                        "expect_audio": True,
                    },
                }
            ]
        },
    )

    profile = load_profile("dating/profile_2", root)

    assert profile.checks[0].id == "check_declared"
    assert profile.checks[0].stage == "qc"


def test_profile_check_prompt_path_traversal_and_symlink_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    outside = tmp_path / "outside.txt"
    outside.write_text("secret rubric", encoding="utf-8")

    make_profile(
        root,
        extra={"checks": [{"id": "a", "kind": "llm", "stage": "qc", "rubric": "../outside.txt"}]},
    )
    with pytest.raises(ProfileError, match="внутри каталога"):
        load_profile("dating/profile_2", root)

    directory = root / "dating" / "profile_2"
    link = directory / "linked.md"
    link.symlink_to(outside)
    data = yaml.safe_load((directory / "profile.yaml").read_text(encoding="utf-8"))
    data["checks"] = [{"id": "a", "kind": "llm", "stage": "qc", "rubric": "linked.md"}]
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True), encoding="utf-8"
    )
    with pytest.raises(ProfileError, match="символической"):
        load_profile("dating/profile_2", root)


def test_uniq_profile_checks_and_legacy_jade_keep_their_meaning(tmp_path: Path) -> None:
    from tests.unit.generator.helpers import make_uniq_profile

    from content_factory.services.generator.profiles import load_uniq_profile

    root = tmp_path / "profiles"
    make_uniq_profile(
        root,
        extra={
            "checks": [
                {
                    "id": "clef_qc",
                    "kind": "clef",
                    "stage": "qc",
                    "questions": {"blur": "кадр размыт"},
                    "thresholds": {"blur": 0.6},
                }
            ]
        },
    )

    profile = load_uniq_profile("uniq/shorts_ru", root)

    assert [check.id for check in profile.checks] == ["clef_qc"]
    assert profile.jade is None
    assert dict(profile.checks[0].questions) == {"blur": "кадр размыт"}
