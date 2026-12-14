"""Title policy: how one profile names its delivered videos."""

from __future__ import annotations

from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.delivery import (
    MAX_TITLE_RULES_LENGTH,
    TitleConfig,
    TitleMode,
    TitlePolicy,
)
from content_factory.services.profiles.fixed_title import FixedTitle
from content_factory.services.profiles.generated_title import GeneratedTitle
from content_factory.services.profiles.none_title import NoneTitle


def title_policy(config: TitleConfig) -> TitlePolicy:
    """Build the title policy of one profile.

    A profile either names every video by one fixed value, asks the title flow
    for a title with its own model and rules, or has no title at all. The
    policy is built from a validated ``delivery.title``; the mode checks here
    also keep programmatically built configs honest.

    Args:
        config: Validated ``delivery.title`` of the profile.

    Returns:
        The policy of the configured mode.

    Raises:
        ProfileError: The mode, its value or the generated settings are
            inconsistent.
    """
    match config.mode:
        case TitleMode.NONE:
            if config.value is not None or config.model is not None or config.rules is not None:
                raise ProfileError("в профиле none-название не принимает value, model и rules")
            return NoneTitle()
        case TitleMode.FIXED:
            if config.model is not None or config.rules is not None:
                raise ProfileError("в профиле fixed-название не принимает model и rules")
            if config.value is None or not config.value.strip():
                raise ProfileError("в профиле fixed-название не задано")
            return FixedTitle(config.value)
        case TitleMode.GENERATED:
            if config.value is not None:
                raise ProfileError("в профиле generated-название не принимает value")
            if config.model is None or not config.model.strip():
                raise ProfileError("в профиле generated-название требует непустой model")
            if any(char.isspace() for char in config.model):
                raise ProfileError("в профиле generated-название требует model без пробелов")
            if config.rules is None or not config.rules.strip():
                raise ProfileError("в профиле generated-название требует непустой rules")
            if len(config.rules) > MAX_TITLE_RULES_LENGTH:
                raise ProfileError(
                    "в профиле generated-название требует rules не длиннее "
                    f"{MAX_TITLE_RULES_LENGTH} символов"
                )
            return GeneratedTitle(config.model, config.rules)
        case _:
            raise ProfileError(f"в профиле неизвестный режим названия: {config.mode!r}")


def general_title_policy() -> TitlePolicy:
    """Build the title policy of a General delivery.

    General has no profile, so the title is always generated with the global
    title model and rules; the policy carries neither of its own.

    Returns:
        The generated policy with unset model and rules.
    """
    return GeneratedTitle()


__all__ = [
    "FixedTitle",
    "GeneratedTitle",
    "NoneTitle",
    "TitlePolicy",
    "general_title_policy",
    "title_policy",
]
