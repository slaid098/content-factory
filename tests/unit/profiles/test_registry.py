"""Read-only profile registry: layout, shared folder and id safety."""

from __future__ import annotations

from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.unit.common.profile_helpers import seed_catalog

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.profiles import list_registry_profiles
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.profiles.api import ProfileCreateRequest
from content_factory.schemas.profiles.delivery import DeliveryInfo, TitleConfig, TitleMode
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileInfo,
    ProfileType,
)
from content_factory.services.profiles.create import create_profile
from content_factory.services.profiles.registry import get_profile, index_profile, list_profiles
from content_factory.utils.profiles import read_profile_identity


def _make_profile(
    root: Path,
    category: str = "dating",
    name: str = "profile_2",
    **values: Any,
) -> Path:
    directory = root / "profiles" / category / name
    directory.mkdir(parents=True)
    data: dict[str, Any] = {
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "assembly"],
        "production": [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}],
        "language": "ru",
        "niche": "dating",
        "width": 512,
        "height": 896,
        "audio": True,
    }
    data.update(values)
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True),
        encoding="utf-8",
    )
    # The registry is the source of the profile list now. Tests that build an
    # invalid profile on purpose keep it out of the list: indexing fails and
    # the YAML alone is not enough to appear in a GET.
    with suppress(ProfileError):
        index_profile(root, f"{category}/{name}")
    return directory


def _identity_data(
    profile_type: object = "shorts",
    method: object = "generation",
    pipeline: object = ("generation", "assembly"),
) -> dict[str, Any]:
    """Build a profile.yaml mapping with an explicit identity."""
    return {
        "profile_type": profile_type,
        "method": method,
        "pipeline": list(pipeline),
    }


@pytest.mark.parametrize(
    ("profile_type", "method", "pipeline"),
    [
        ("shorts", "generation", ["generation", "assembly"]),
        ("shorts", "generation", ["generation", "text", "assembly"]),
        ("shorts", "programmatic", ["generation", "assembly"]),
        ("shorts", "programmatic", ["generation", "text", "assembly"]),
        ("posts", "programmatic", ["generation", "text", "assembly"]),
        ("shorts", "uniqueization", ["uniq", "qc", "assembly"]),
        ("shorts", "uniqueization", ["uniq", "qc", "text", "assembly"]),
    ],
)
def test_identity_accepts_every_allowed_pipeline(
    profile_type: str,
    method: str,
    pipeline: list[str],
) -> None:
    identity = read_profile_identity(
        _identity_data(profile_type, method, pipeline),
        "dating/profile_1",
    )

    assert identity.profile_type.value == profile_type
    assert identity.method.value == method
    assert [block.value for block in identity.pipeline] == pipeline


@pytest.mark.parametrize(
    "value",
    [None, "video", "legacy", "shorts+posts", ["shorts", "posts"]],
)
def test_identity_requires_an_explicit_known_profile_type(value: object) -> None:
    data = _identity_data()
    if value is None:
        del data["profile_type"]
    else:
        data["profile_type"] = value

    with pytest.raises(ProfileError, match="profile_type"):
        read_profile_identity(data, "dating/profile_1")


@pytest.mark.parametrize(
    "value",
    [None, "manual", "generation+uniqueization", ["generation", "uniqueization"]],
)
def test_identity_requires_an_explicit_known_method(value: object) -> None:
    data = _identity_data()
    if value is None:
        del data["method"]
    else:
        data["method"] = value

    with pytest.raises(ProfileError, match="method"):
        read_profile_identity(data, "dating/profile_1")


@pytest.mark.parametrize(
    ("profile_type", "method", "pipeline", "message"),
    [
        ("shorts", "generation", None, "pipeline"),
        ("shorts", "generation", [], "pipeline"),
        ("shorts", "generation", ["generation", "render", "assembly"], "неизвестный блок"),
        ("shorts", "generation", ["generation", "generation", "assembly"], "повтор блока"),
        ("shorts", "generation", [1, "assembly"], "должен быть строкой"),
        ("shorts", "generation", ["assembly", "generation"], "недопустимый pipeline"),
        ("shorts", "generation", ["generation", "uniq", "assembly"], "недопустимый pipeline"),
        ("shorts", "generation", ["generation", "text", "assembly", "qc"], "недопустимый pipeline"),
        ("shorts", "generation", ["generation", "text"], "недопустимый pipeline"),
        ("shorts", "generation", ["generation", "qc", "assembly"], "недопустимый pipeline"),
        ("shorts", "generation", ["generation", "text"], "недопустимый pipeline"),
        (
            "shorts",
            "uniqueization",
            ["uniq", "qc", "generation", "assembly"],
            "недопустимый pipeline",
        ),
        ("shorts", "uniqueization", ["uniq", "assembly"], "недопустимый pipeline"),
        ("shorts", "uniqueization", ["uniq", "qc", "text"], "недопустимый pipeline"),
        ("posts", "generation", ["generation", "assembly"], "не поддержано"),
        ("posts", "uniqueization", ["uniq", "qc", "assembly"], "не поддержано"),
    ],
)
def test_identity_rejects_a_broken_pipeline(
    profile_type: str,
    method: str,
    pipeline: object,
    message: str,
) -> None:
    data = _identity_data(profile_type, method)
    if pipeline is None:
        del data["pipeline"]
    else:
        data["pipeline"] = pipeline

    with pytest.raises(ProfileError, match=message):
        read_profile_identity(data, "dating/profile_1")


def test_lists_profiles_sorted_by_id_and_reads_fields(tmp_path: Path) -> None:
    _make_profile(tmp_path, "other", "profile_1", language="en", niche="auto", audio=False)
    _make_profile(tmp_path, "dating", "profile_2")
    _make_profile(tmp_path, "dating", "profile_1")

    profiles = list_profiles(tmp_path)

    assert [profile.id for profile in profiles] == [
        "dating/profile_1",
        "dating/profile_2",
        "other/profile_1",
    ]
    first = profiles[0]
    assert first.category == "dating"
    assert first.name == "profile_1"
    assert first.language == "ru"
    assert first.niche == "dating"
    assert first.width == 512
    assert first.height == 896
    assert first.audio is True
    assert first.dir == tmp_path / "profiles" / "dating" / "profile_1"


def test_empty_theme_is_not_derived_from_category(tmp_path: Path) -> None:
    _make_profile(tmp_path, "auto", "profile_1", niche="")

    assert list_profiles(tmp_path) == ()


def test_shared_directory_is_not_a_profile(tmp_path: Path) -> None:
    _make_profile(tmp_path, "_shared", "fonts")
    _make_profile(tmp_path, "dating", "profile_2")

    profiles = list_profiles(tmp_path)

    assert [profile.id for profile in profiles] == ["dating/profile_2"]


def test_directory_without_profile_yaml_is_skipped(tmp_path: Path) -> None:
    _make_profile(tmp_path, "dating", "profile_2")
    (tmp_path / "profiles" / "dating" / "draft").mkdir(parents=True)

    assert [profile.id for profile in list_profiles(tmp_path)] == ["dating/profile_2"]


def test_broken_yaml_skips_only_that_profile(
    tmp_path: Path,
    log_records: list[dict[str, Any]],
) -> None:
    _make_profile(tmp_path, "dating", "profile_1")
    broken = _make_profile(tmp_path, "dating", "profile_2")
    (broken / "profile.yaml").write_text("width: [\n", encoding="utf-8")

    profiles = list_profiles(tmp_path)

    assert [profile.id for profile in profiles] == ["dating/profile_1"]
    assert any(
        record["level"].name == "WARNING" and "dating/profile_2" in record["message"]
        for record in log_records
    )


def test_non_utf8_yaml_skips_only_that_profile(
    tmp_path: Path,
    log_records: list[dict[str, Any]],
) -> None:
    _make_profile(tmp_path, "dating", "profile_1")
    broken = _make_profile(tmp_path, "dating", "profile_2")
    (broken / "profile.yaml").write_bytes(b"width: \xff\n")

    profiles = list_profiles(tmp_path)

    assert [profile.id for profile in profiles] == ["dating/profile_1"]
    assert any(
        record["level"].name == "WARNING" and "dating/profile_2" in record["message"]
        for record in log_records
    )
    with pytest.raises(ProfileError, match="профиль не найден"):
        get_profile(tmp_path, "dating/profile_2")


def test_get_profile_rejects_shared_directory(tmp_path: Path) -> None:
    _make_profile(tmp_path, "_shared", "fonts")

    with pytest.raises(ProfileError, match="профил"):
        get_profile(tmp_path, "_shared/fonts")


def test_get_profile_requires_profile_yaml(tmp_path: Path) -> None:
    (tmp_path / "profiles" / "dating" / "draft").mkdir(parents=True)

    with pytest.raises(ProfileError, match="профиль не найден"):
        get_profile(tmp_path, "dating/draft")


def test_invalid_profile_field_skips_only_that_profile(tmp_path: Path) -> None:
    _make_profile(tmp_path, "dating", "profile_1")
    _make_profile(tmp_path, "dating", "profile_2", width=0)

    assert [profile.id for profile in list_profiles(tmp_path)] == ["dating/profile_1"]


@pytest.mark.parametrize("root", ["missing", "empty"])
def test_missing_or_empty_profiles_root_yields_empty_tuple(tmp_path: Path, root: str) -> None:
    if root == "empty":
        (tmp_path / "profiles").mkdir()

    assert list_profiles(tmp_path) == ()


def test_get_profile_returns_one_profile(tmp_path: Path) -> None:
    _make_profile(tmp_path, "dating", "profile_2", language="en", audio=False)

    profile = get_profile(tmp_path, "dating/profile_2")

    assert profile.id == "dating/profile_2"
    assert profile.language == "en"
    assert profile.audio is False


def test_get_profile_rejects_missing_profile(tmp_path: Path) -> None:
    with pytest.raises(ProfileError, match="профиль не найден"):
        get_profile(tmp_path, "dating/profile_2")


@pytest.mark.parametrize(
    "profile_id",
    [
        "",
        "profile_2",
        "a/b/c",
        "dating//profile_2",
        "dating/../profile_2",
        "../dating/profile_2",
        "/etc/passwd",
        "dating\\profile_2",
        ".",
        "dating/.",
    ],
)
def test_get_profile_rejects_unsafe_ids(tmp_path: Path, profile_id: str) -> None:
    with pytest.raises(ProfileError, match="профил"):
        get_profile(tmp_path, profile_id)


def test_get_profile_rejects_invalid_language(tmp_path: Path) -> None:
    _make_profile(tmp_path, "dating", "profile_2", language="RU")

    with pytest.raises(ProfileError, match="профиль не найден"):
        get_profile(tmp_path, "dating/profile_2")


def test_get_profile_rejects_invalid_niche(tmp_path: Path) -> None:
    _make_profile(tmp_path, "dating", "profile_2", niche="Dating")

    with pytest.raises(ProfileError, match="профиль не найден"):
        get_profile(tmp_path, "dating/profile_2")


def test_get_profile_rejects_non_positive_size(tmp_path: Path) -> None:
    _make_profile(tmp_path, "dating", "profile_2", height=-1)

    with pytest.raises(ProfileError, match="профиль не найден") as raised:
        get_profile(tmp_path, "dating/profile_2")

    assert str(tmp_path) not in str(raised.value)


def test_registry_does_not_need_prompts_fonts_or_looks(tmp_path: Path) -> None:
    _make_profile(tmp_path, "dating", "profile_2")

    profile = get_profile(tmp_path, "dating/profile_2")

    assert sorted(path.name for path in profile.dir.iterdir()) == ["profile.yaml"]


def test_profile_without_delivery_is_none_without_hashtags(tmp_path: Path) -> None:
    _make_profile(tmp_path, "dating", "profile_2")

    profile = get_profile(tmp_path, "dating/profile_2")

    assert profile.delivery == DeliveryInfo(
        title=TitleConfig(mode=TitleMode.NONE),
        hashtags=(),
    )


@pytest.mark.parametrize("delivery", [None, {}])
def test_empty_delivery_is_none_without_hashtags(
    tmp_path: Path,
    delivery: object,
) -> None:
    _make_profile(tmp_path, "dating", "profile_2", delivery=delivery)

    assert get_profile(tmp_path, "dating/profile_2").delivery == DeliveryInfo()


def test_fixed_delivery_keeps_title_with_emoji_and_unique_hashtags(tmp_path: Path) -> None:
    _make_profile(
        tmp_path,
        "dating",
        "profile_2",
        delivery={
            "title": {
                "mode": "fixed",
                "value": "Давай знакомиться, ищу счастье ✨",
            },
            "hashtags": ["#знакомиться", "#Dating", "#dating", "познакомимся"],
        },
    )

    delivery = get_profile(tmp_path, "dating/profile_2").delivery

    assert delivery == DeliveryInfo(
        title=TitleConfig(
            mode=TitleMode.FIXED,
            value="Давай знакомиться, ищу счастье ✨",
        ),
        hashtags=("#знакомиться", "#Dating", "#познакомимся"),
    )


def test_fixed_title_collapses_whitespace(tmp_path: Path) -> None:
    _make_profile(
        tmp_path,
        "dating",
        "profile_2",
        delivery={"title": {"mode": "fixed", "value": "  Давай \n знакомиться  "}},
    )

    assert get_profile(tmp_path, "dating/profile_2").delivery.title.value == ("Давай знакомиться")


@pytest.mark.parametrize(
    "delivery",
    [
        "fixed",
        {"title": "fixed"},
        {"title": None},
        {"title": {}},
        {"title": {"value": "Название"}},
        {"title": {"mode": "unknown"}},
        {"title": {"mode": None}},
        {"title": {"mode": 123}},
        {"title": {"mode": "none", "value": "Название"}},
        {"title": {"mode": "none", "model": "model"}},
        {"title": {"mode": "none", "rules": "rules"}},
        {"title": {"mode": "none", "extra": True}},
        {"title": {True: True}},
        {"title": {"mode": "fixed"}},
        {"title": {"mode": "fixed", "value": 123}},
        {"title": {"mode": "fixed", "value": "   "}},
        {"title": {"mode": "fixed", "value": "я" * 101}},
        {"title": {"mode": "fixed", "value": "Название", "model": "model"}},
        {"title": {"mode": "fixed", "value": "Название", "rules": "rules"}},
        {"title": {"mode": "generated"}},
        {"title": {"mode": "generated", "model": "model"}},
        {"title": {"mode": "generated", "rules": "rules"}},
        {"title": {"mode": "generated", "model": "", "rules": "rules"}},
        {"title": {"mode": "generated", "model": "model name", "rules": "rules"}},
        {"title": {"mode": "generated", "model": "model", "rules": "   "}},
        {"title": {"mode": "generated", "model": "model", "rules": "я" * 4001}},
        {"title": {"mode": "generated", "model": "model", "rules": "rules", "value": "Название"}},
        {"title": {"mode": "generated", "model": "model", "rules": "rules", "value": None}},
        {"title": {"mode": "generated", "model": "model", "rules": "rules", "extra": True}},
        {"hashtags": "#tag"},
        {"hashtags": [42]},
        {"hashtags": [""]},
        {"hashtags": ["#"]},
        {"hashtags": ["пробел внутри"]},
        {"hashtags": [f"#tag{index}" for index in range(11)]},
    ],
)
def test_invalid_delivery_skips_only_that_profile(
    tmp_path: Path,
    delivery: object,
) -> None:
    _make_profile(tmp_path, "dating", "profile_1")
    _make_profile(tmp_path, "dating", "profile_2", delivery=delivery)

    assert [profile.id for profile in list_profiles(tmp_path)] == ["dating/profile_1"]
    with pytest.raises(ProfileError, match="профиль не найден"):
        get_profile(tmp_path, "dating/profile_2")


def test_generated_delivery_reads_model_and_rules(tmp_path: Path) -> None:
    _make_profile(
        tmp_path,
        "dating",
        "profile_2",
        delivery={
            "title": {
                "mode": "generated",
                "model": "profile-model",
                "rules": "- Сначала крючок.\n- Потом деталь.",
            }
        },
    )

    delivery = get_profile(tmp_path, "dating/profile_2").delivery

    assert delivery.title == TitleConfig(
        mode=TitleMode.GENERATED,
        model="profile-model",
        rules="- Сначала крючок.\n- Потом деталь.",
    )


def test_none_delivery_is_read_explicitly(tmp_path: Path) -> None:
    _make_profile(
        tmp_path,
        "dating",
        "profile_2",
        delivery={"title": {"mode": "none"}},
    )

    assert get_profile(tmp_path, "dating/profile_2").delivery == DeliveryInfo(
        title=TitleConfig(mode=TitleMode.NONE)
    )


def test_profile_info_without_delivery_uses_none_default(tmp_path: Path) -> None:
    profile = ProfileInfo(
        id="dating/profile_1",
        category="dating",
        name="profile_1",
        language="ru",
        niche="dating",
        width=544,
        height=960,
        audio=True,
        dir=tmp_path / "profiles" / "dating" / "profile_1",
        profile_type=ProfileType.SHORTS,
        method=ProductionMethod.GENERATION,
        pipeline=(PipelineBlock.GENERATION, PipelineBlock.ASSEMBLY),
    )

    assert profile.delivery == DeliveryInfo()


def test_reads_profile_title_and_summary(tmp_path: Path) -> None:
    _make_profile(
        tmp_path,
        "dating",
        "profile_2",
        title="  Знакомства для 30+  ",
        summary="  Спокойные знакомства с акцентом на серьёзные отношения.  ",
    )

    profile = get_profile(tmp_path, "dating/profile_2")

    assert profile.title == "Знакомства для 30+"
    assert profile.summary == "Спокойные знакомства с акцентом на серьёзные отношения."


@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_or_blank_title_and_summary_are_none(
    tmp_path: Path,
    value: object,
) -> None:
    _make_profile(tmp_path, "dating", "profile_2", title=value, summary=value)

    profile = get_profile(tmp_path, "dating/profile_2")

    assert profile.title is None
    assert profile.summary is None


def test_profile_without_description_fields_has_none(tmp_path: Path) -> None:
    _make_profile(tmp_path, "dating", "profile_2")

    profile = get_profile(tmp_path, "dating/profile_2")

    assert profile.title is None
    assert profile.summary is None


def test_shorts_profile_outputs_video(tmp_path: Path) -> None:
    _make_profile(tmp_path, "dating", "profile_2")

    profile = get_profile(tmp_path, "dating/profile_2")

    assert profile.outputs == frozenset({ContentType.VIDEO})
    assert profile.profile_type is ProfileType.SHORTS
    assert profile.method is ProductionMethod.GENERATION


def test_posts_profile_outputs_photo(tmp_path: Path) -> None:
    _make_profile(
        tmp_path,
        "dating",
        "profile_2",
        profile_type="posts",
        method="programmatic",
        pipeline=["generation", "text", "assembly"],
        production=[{"producer": "card", "type": "photo", "qa": ["image"]}],
    )

    profile = get_profile(tmp_path, "dating/profile_2")

    assert profile.outputs == frozenset({ContentType.PHOTO})
    assert profile.profile_type is ProfileType.POSTS
    assert profile.method is ProductionMethod.PROGRAMMATIC


def test_production_step_without_type_outputs_video(tmp_path: Path) -> None:
    _make_profile(
        tmp_path,
        "dating",
        "profile_2",
        production=[{"producer": "vast"}],
    )

    assert get_profile(tmp_path, "dating/profile_2").outputs == frozenset({ContentType.VIDEO})


@pytest.mark.parametrize(
    "production",
    [
        "photo",
        [],
        [42],
        [{"type": "photo"}],
        [{"producer": "vast", "type": "audio"}],
        [{"producer": "vast"}, {"producer": "vast"}],
        [{"producer": "unknown", "type": "video"}],
        [{"producer": "card", "type": "video"}],
        [{"producer": "vast", "qa": ["unknown"]}],
        [{"producer": "card", "type": "photo", "qa": ["mp4"]}],
    ],
)
def test_invalid_production_skips_only_that_profile(
    tmp_path: Path,
    production: object,
    log_records: list[dict[str, Any]],
) -> None:
    _make_profile(tmp_path, "dating", "profile_1")
    _make_profile(tmp_path, "dating", "profile_2", production=production)

    assert [profile.id for profile in list_profiles(tmp_path)] == ["dating/profile_1"]
    assert any(
        record["level"].name == "WARNING" and "dating/profile_2" in record["message"]
        for record in log_records
    )
    with pytest.raises(ProfileError, match="профиль не найден"):
        get_profile(tmp_path, "dating/profile_2")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("title", 42),
        ("title", "я"),
        ("title", "я" * 81),
        ("title", "Первая строка\nвторая"),
        ("title", "abc\x00def"),
        ("title", "abc\u202edef"),
        ("title", "\ud800\ud800\ud800"),
        ("summary", 42),
        ("summary", "коротко"),
        ("summary", "я" * 301),
        ("summary", "Первая строка\nвторая"),
        ("summary", "я" * 10 + "\x00" + "я" * 10),
        ("summary", "я" * 10 + "\u202e" + "я" * 10),
        ("summary", "\ud800" * 20),
    ],
)
def test_invalid_description_field_skips_only_that_profile(
    tmp_path: Path,
    field: str,
    value: object,
) -> None:
    _make_profile(tmp_path, "dating", "profile_1")
    _make_profile(tmp_path, "dating", "profile_2", **{field: value})

    assert [profile.id for profile in list_profiles(tmp_path)] == ["dating/profile_1"]
    with pytest.raises(ProfileError, match="профиль не найден"):
        get_profile(tmp_path, "dating/profile_2")


def test_lone_surrogate_title_is_skipped_without_crashing_the_list(tmp_path: Path) -> None:
    _make_profile(tmp_path, "dating", "profile_1")
    _make_profile(tmp_path, "dating", "profile_2", title="\ud800" * 3)

    profiles = list_profiles(tmp_path)

    assert [profile.id for profile in profiles] == ["dating/profile_1"]


def test_created_profile_is_registered_with_theme_as_niche(tmp_path: Path) -> None:
    seed_catalog(tmp_path, themes=("psychology",), languages=("ru",))
    request = ProfileCreateRequest.model_validate(
        {
            "category": "psychology",
            "name": "profile_new",
            "profile_type": "shorts",
            "method": "generation",
            "pipeline": ["generation", "assembly"],
            "language": "ru",
            "theme": "psychology",
            "recipe": {
                "variants": {
                    "main": {
                        "type": "video",
                        "steps": [{"id": "gen", "cube": "prompts"}],
                    }
                }
            },
        }
    )

    created = create_profile(tmp_path, request)
    listed = list_profiles(tmp_path)

    assert created.niche == "psychology"
    assert [profile.id for profile in listed] == ["psychology/profile_new"]
    assert listed[0].niche == "psychology"
    assert get_profile(tmp_path, "psychology/profile_new").recipe_outputs == (ContentType.VIDEO,)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        rows = list_registry_profiles(connection)
    finally:
        connection.close()
    assert rows[0].deliverable is True


def test_multi_channel_defaults_to_false_and_ignores_yaml_key(tmp_path: Path) -> None:
    _make_profile(tmp_path, "dating", "profile_2", multi_channel=True)

    profile = get_profile(tmp_path, "dating/profile_2")

    assert profile.multi_channel is False
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        rows = list_registry_profiles(connection)
    finally:
        connection.close()
    assert rows[0].multi_channel is False


def test_multi_channel_true_survives_reindex_and_lookups(tmp_path: Path) -> None:
    _make_profile(tmp_path, "dating", "profile_2")
    index_profile(tmp_path, "dating/profile_2", multi_channel=True)
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        connection.execute(
            "INSERT INTO profile_aliases (alias, profile_id) VALUES (?, ?)",
            ("legacy/profile_old", "dating/profile_2"),
        )
        connection.commit()
    finally:
        connection.close()

    index_profile(tmp_path, "dating/profile_2")

    assert get_profile(tmp_path, "dating/profile_2").multi_channel is True
    assert get_profile(tmp_path, "profile_2").multi_channel is True
    assert get_profile(tmp_path, "legacy/profile_old").multi_channel is True
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        rows = list_registry_profiles(connection)
    finally:
        connection.close()
    assert rows[0].multi_channel is True


def test_multi_channel_explicit_false_overwrites_a_stored_true(tmp_path: Path) -> None:
    _make_profile(tmp_path, "dating", "profile_2")
    index_profile(tmp_path, "dating/profile_2", multi_channel=True)

    index_profile(tmp_path, "dating/profile_2", multi_channel=False)

    assert get_profile(tmp_path, "dating/profile_2").multi_channel is False


def _make_recipe_profile(
    root: Path,
    name: str = "profile_2",
    *,
    recipe: object = None,
    category: str = "dating",
    **extra: Any,
) -> Path:
    """Create and index a recipe-only profile without any legacy assets."""
    directory = root / "profiles" / category / name
    directory.mkdir(parents=True)
    data: dict[str, Any] = {
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "assembly"],
        "language": "ru",
        "niche": "dating",
        "recipe": recipe
        if recipe is not None
        else {
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [{"id": "gen", "cube": "prompts"}],
                }
            }
        },
    }
    data.update(extra)
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True),
        encoding="utf-8",
    )
    with suppress(ProfileError):
        index_profile(root, f"{category}/{name}")
    return directory


def test_recipe_only_profile_is_listed_and_fetched_without_width_height(tmp_path: Path) -> None:
    _make_recipe_profile(tmp_path)

    listed = list_profiles(tmp_path)
    profile = get_profile(tmp_path, "dating/profile_2")

    assert [item.id for item in listed] == ["dating/profile_2"]
    assert profile.width is None
    assert profile.height is None
    assert profile.outputs == frozenset({ContentType.VIDEO})


def test_recipe_variants_of_both_types_union_outputs_in_order(tmp_path: Path) -> None:
    _make_recipe_profile(
        tmp_path,
        recipe={
            "variants": {
                "clips": {
                    "type": "video",
                    "steps": [{"id": "gen", "cube": "prompts"}],
                },
                "cards": {
                    "type": "photo",
                    "steps": [{"id": "draw", "cube": "patch"}],
                },
            }
        },
    )

    profile = get_profile(tmp_path, "dating/profile_2")

    assert profile.recipe_outputs == (ContentType.VIDEO, ContentType.PHOTO)
    assert profile.outputs == frozenset({ContentType.VIDEO, ContentType.PHOTO})


def test_recipe_only_profile_resolves_file_markers_from_its_directory(tmp_path: Path) -> None:
    directory = _make_recipe_profile(
        tmp_path,
        recipe={
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [
                        {
                            "id": "gen",
                            "cube": "prompts",
                            "config": {"settings": {"$file": "settings.json"}},
                        }
                    ],
                }
            }
        },
    )
    (directory / "settings.json").write_text('{"count": 3}', encoding="utf-8")

    assert get_profile(tmp_path, "dating/profile_2").outputs == frozenset({ContentType.VIDEO})


def test_broken_recipe_variants_skip_only_that_profile(tmp_path: Path) -> None:
    _make_recipe_profile(tmp_path, "profile_1")
    _make_recipe_profile(
        tmp_path,
        "profile_2",
        recipe={
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [{"id": "gen", "cube": "missing"}],
                }
            }
        },
    )

    assert [profile.id for profile in list_profiles(tmp_path)] == ["dating/profile_1"]
    with pytest.raises(ProfileError, match="профиль не найден"):
        get_profile(tmp_path, "dating/profile_2")


def test_profile_with_production_and_variants_is_skipped(tmp_path: Path) -> None:
    _make_recipe_profile(tmp_path, "profile_1")
    directory = _make_recipe_profile(tmp_path, "profile_2")
    data = yaml.safe_load((directory / "profile.yaml").read_text(encoding="utf-8"))
    data["production"] = [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}]
    (directory / "profile.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")

    assert [profile.id for profile in list_profiles(tmp_path)] == ["dating/profile_1"]
    with pytest.raises(ProfileError, match="профиль не найден"):
        get_profile(tmp_path, "dating/profile_2")


def test_recipe_uniqueization_profile_is_accepted_without_legacy_keys(tmp_path: Path) -> None:
    _make_recipe_profile(
        tmp_path,
        method="uniqueization",
        pipeline=["uniq", "qc", "assembly"],
        recipe={
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [{"id": "uniq", "cube": "prompts"}],
                }
            }
        },
    )

    profile = get_profile(tmp_path, "dating/profile_2")

    assert [item.id for item in list_profiles(tmp_path)] == ["dating/profile_2"]
    assert profile.method is ProductionMethod.UNIQUEIZATION
    assert not hasattr(profile, "engine_profile")
    assert not hasattr(profile, "content_id")
    assert profile.deliverable is False


def _write_recipe_yaml(root: Path, name: str, **extra: Any) -> Path:
    """Write a recipe profile without indexing it."""
    directory = root / "profiles" / "dating" / name
    directory.mkdir(parents=True)
    data: dict[str, Any] = {
        "profile_type": "shorts",
        "method": "generation",
        "pipeline": ["generation", "assembly"],
        "language": "ru",
        "niche": "dating",
        "recipe": {
            "variants": {
                "main": {
                    "type": "video",
                    "steps": [{"id": "gen", "cube": "prompts"}],
                }
            }
        },
    }
    data.update(extra)
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True),
        encoding="utf-8",
    )
    return directory


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("production", [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}]),
        ("generator", {"count": 5}),
        ("engine_profile", "uniq/segment-speed-v1"),
        ("content_id", {"max_similarity": 0.5}),
    ],
)
def test_index_profile_rejects_legacy_keys_of_a_recipe_profile(
    tmp_path: Path,
    key: str,
    value: object,
) -> None:
    _write_recipe_yaml(tmp_path, "profile_2", **{key: value})

    with pytest.raises(ProfileError, match="legacy-ключи"):
        index_profile(tmp_path, "dating/profile_2")

    assert list_profiles(tmp_path) == ()
    connection = connect(tmp_path / DB_DIR / DB_FILENAME)
    try:
        assert list_registry_profiles(connection) == ()
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("production", [{"producer": "vast", "type": "video", "qa": ["clef", "mp4"]}]),
        ("generator", {"count": 5}),
        ("engine_profile", "uniq/segment-speed-v1"),
        ("content_id", {"max_similarity": 0.5}),
    ],
)
def test_recipe_profile_with_a_legacy_key_is_hidden_from_list_and_get(
    tmp_path: Path,
    key: str,
    value: object,
) -> None:
    _make_recipe_profile(tmp_path, "profile_1")
    directory = _make_recipe_profile(tmp_path, "profile_2")
    data = yaml.safe_load((directory / "profile.yaml").read_text(encoding="utf-8"))
    data[key] = value
    (directory / "profile.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")

    assert [profile.id for profile in list_profiles(tmp_path)] == ["dating/profile_1"]
    with pytest.raises(ProfileError):
        get_profile(tmp_path, "dating/profile_2")
