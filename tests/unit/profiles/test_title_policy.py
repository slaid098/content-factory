"""Explicit title policy of a profile: none, fixed and generated."""

from __future__ import annotations

import pytest

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.delivery import (
    DeliveryInfo,
    TitleConfig,
    TitleMode,
)
from content_factory.services.profiles import general_title_policy, title_policy
from content_factory.services.profiles.fixed_title import FixedTitle
from content_factory.services.profiles.generated_title import GeneratedTitle
from content_factory.services.profiles.none_title import NoneTitle
from content_factory.utils.profiles import read_profile_delivery

_SHA256 = "a" * 64
_LABEL = "dating/profile_1"


def _delivery(title: object) -> dict[str, object]:
    """Build a profile mapping with one ``delivery.title`` value."""
    return {"delivery": {"title": title}}


def test_default_title_config_is_none() -> None:
    config = TitleConfig()

    assert config.mode is TitleMode.NONE
    assert config.value is None
    assert config.model is None
    assert config.rules is None
    assert DeliveryInfo().title == config


@pytest.mark.parametrize("data", [{}, {"delivery": None}, {"delivery": {}}])
def test_missing_delivery_is_none(data: dict[str, object]) -> None:
    assert read_profile_delivery(data, _LABEL).title.mode is TitleMode.NONE


def test_missing_title_block_is_none() -> None:
    delivery = read_profile_delivery({"delivery": {"hashtags": ["#tag"]}}, _LABEL)

    assert delivery.title == TitleConfig(mode=TitleMode.NONE)
    assert delivery.hashtags == ("#tag",)


@pytest.mark.parametrize(
    "title",
    [{}, {"value": "Название"}, {"value": None}, {"model": "model"}, {"rules": "rules"}],
)
def test_title_block_requires_mode(title: dict[str, object]) -> None:
    with pytest.raises(ProfileError, match="mode"):
        read_profile_delivery(_delivery(title), _LABEL)


def test_none_policy_has_no_title_and_needs_no_generation() -> None:
    config = read_profile_delivery(_delivery({"mode": "none"}), _LABEL).title

    policy = title_policy(config)

    assert isinstance(policy, NoneTitle)
    assert policy.needs_generation is False
    assert policy.title_for(_SHA256, {}) is None
    assert policy.title_for(_SHA256, {_SHA256: "Старое название"}) is None


@pytest.mark.parametrize("field", ["value", "model", "rules"])
def test_none_rejects_fields_of_another_mode(field: str) -> None:
    title = {"mode": "none", field: "x"}

    with pytest.raises(ProfileError, match=f"none-название.*{field}"):
        read_profile_delivery(_delivery(title), _LABEL)


def test_policy_rejects_none_with_foreign_fields() -> None:
    with pytest.raises(ProfileError, match="none-название"):
        title_policy(TitleConfig(mode=TitleMode.NONE, value="Название"))


def test_fixed_policy_returns_profile_title_without_generation() -> None:
    config = read_profile_delivery(
        _delivery({"mode": "fixed", "value": "Давай знакомиться ✨"}),
        _LABEL,
    ).title

    policy = title_policy(config)

    assert config == TitleConfig(mode=TitleMode.FIXED, value="Давай знакомиться ✨")
    assert isinstance(policy, FixedTitle)
    assert policy.needs_generation is False
    assert policy.title_for(_SHA256, {}) == "Давай знакомиться ✨"
    assert policy.title_for(_SHA256, {_SHA256: "Старое название"}) == "Давай знакомиться ✨"


@pytest.mark.parametrize("value", [None, "", "   ", 123])
def test_fixed_requires_a_non_empty_value(value: object) -> None:
    with pytest.raises(ProfileError, match="fixed-название"):
        read_profile_delivery(_delivery({"mode": "fixed", "value": value}), _LABEL)


def test_fixed_without_value_is_rejected_by_the_policy() -> None:
    with pytest.raises(ProfileError, match="fixed-название"):
        title_policy(TitleConfig(mode=TitleMode.FIXED))


@pytest.mark.parametrize("field", ["model", "rules"])
def test_fixed_rejects_fields_of_another_mode(field: str) -> None:
    title = {"mode": "fixed", "value": "Название", field: "x"}

    with pytest.raises(ProfileError, match=f"fixed-название.*{field}"):
        read_profile_delivery(_delivery(title), _LABEL)


def test_policy_rejects_fixed_with_generated_fields() -> None:
    with pytest.raises(ProfileError, match="fixed-название"):
        title_policy(TitleConfig(mode=TitleMode.FIXED, value="Название", model="model"))


def test_generated_policy_carries_model_and_rules() -> None:
    config = read_profile_delivery(
        _delivery({"mode": "generated", "model": "profile-model", "rules": "- Be short."}),
        _LABEL,
    ).title

    policy = title_policy(config)

    assert config == TitleConfig(
        mode=TitleMode.GENERATED,
        model="profile-model",
        rules="- Be short.",
    )
    assert isinstance(policy, GeneratedTitle)
    assert policy.needs_generation is True
    assert policy.model == "profile-model"
    assert policy.rules == "- Be short."
    assert policy.title_for(_SHA256, {_SHA256: "Название"}) == "Название"


def test_general_policy_is_generated_without_profile_model_and_rules() -> None:
    policy = general_title_policy()

    assert isinstance(policy, GeneratedTitle)
    assert policy.needs_generation is True
    assert policy.model is None
    assert policy.rules is None
    assert policy.title_for(_SHA256, {_SHA256: "Название"}) == "Название"


@pytest.mark.parametrize(
    "title",
    [
        {"mode": "generated"},
        {"mode": "generated", "model": "profile-model"},
        {"mode": "generated", "rules": "- Be short."},
        {"mode": "generated", "model": "", "rules": "- Be short."},
        {"mode": "generated", "model": "  ", "rules": "- Be short."},
        {"mode": "generated", "model": 123, "rules": "- Be short."},
        {"mode": "generated", "model": "profile-model", "rules": ""},
        {"mode": "generated", "model": "profile-model", "rules": "   "},
        {"mode": "generated", "model": "profile-model", "rules": 123},
    ],
)
def test_generated_requires_model_and_rules(title: dict[str, object]) -> None:
    with pytest.raises(ProfileError, match="model|rules"):
        read_profile_delivery(_delivery(title), _LABEL)


@pytest.mark.parametrize("value", ["Название", "", None])
def test_generated_rejects_value(value: object) -> None:
    title = {"mode": "generated", "model": "profile-model", "rules": "- Be short.", "value": value}

    with pytest.raises(ProfileError, match="value"):
        read_profile_delivery(_delivery(title), _LABEL)


@pytest.mark.parametrize("model", ["profile model", " profile-model", "profile-model "])
def test_model_has_no_whitespace(model: str) -> None:
    title = {"mode": "generated", "model": model, "rules": "- Be short."}

    with pytest.raises(ProfileError, match="model"):
        read_profile_delivery(_delivery(title), _LABEL)


def test_rules_accepts_the_maximum_length_and_rejects_more() -> None:
    title = {"mode": "generated", "model": "profile-model", "rules": "я" * 4000}
    assert read_profile_delivery(_delivery(title), _LABEL).title.rules == "я" * 4000

    title["rules"] = "я" * 4001
    with pytest.raises(ProfileError, match="4000"):
        read_profile_delivery(_delivery(title), _LABEL)


def test_rules_are_a_literal_block_without_placeholders() -> None:
    rules = "- Keep {language} literal and never substitute placeholders."

    config = read_profile_delivery(
        _delivery({"mode": "generated", "model": "profile-model", "rules": rules}),
        _LABEL,
    ).title

    assert config.rules == rules


def test_unknown_fields_of_title_are_rejected() -> None:
    title = {
        "mode": "generated",
        "model": "profile-model",
        "rules": "- Be short.",
        "extra": True,
    }

    with pytest.raises(ProfileError, match="неизвестные поля"):
        read_profile_delivery(_delivery(title), _LABEL)


def test_non_string_fields_of_title_are_rejected() -> None:
    title = {"mode": "generated", "model": "profile-model", "rules": "- Be short.", True: True}

    with pytest.raises(ProfileError, match="нестроковое поле"):
        read_profile_delivery(_delivery(title), _LABEL)


@pytest.mark.parametrize("mode", ["unknown", None, 123])
def test_unknown_mode_is_rejected(mode: object) -> None:
    with pytest.raises(ProfileError, match="режим названия"):
        read_profile_delivery(_delivery({"mode": mode}), _LABEL)


def test_generated_config_without_model_and_rules_is_rejected_by_policy() -> None:
    with pytest.raises(ProfileError, match="model"):
        title_policy(TitleConfig(mode=TitleMode.GENERATED))


def test_generated_config_without_rules_is_rejected_by_policy() -> None:
    with pytest.raises(ProfileError, match="rules"):
        title_policy(TitleConfig(mode=TitleMode.GENERATED, model="profile-model"))
