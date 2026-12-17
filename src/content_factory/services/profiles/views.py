"""Read-side response mappers of generator profiles."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Literal, cast

import yaml
from loguru import logger

from content_factory.constants import language_label
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.profiles.api import (
    LanguageOption,
    ProductionCheck,
    ProductionStep,
    ProfileContentIdSettings,
    ProfileDeliverySettings,
    ProfileOverlayStyle,
    ProfileRentSettings,
    ProfileResponse,
    ProfileSettings,
    ProfileTextSettings,
    ProfileVideoSettings,
)
from content_factory.schemas.profiles.registry import (
    ProductionMethod,
    ProfileInfo,
    ProfileType,
)
from content_factory.schemas.steps.settings import (
    EMPTY_STATE,
    StepMode,
    StepName,
    StepSettings,
    StepState,
    default_settings,
    is_applicable,
)
from content_factory.services import production
from content_factory.services.profiles.reports import latest_run

_LOOKS_FILENAME = "looks.yaml"


def _cards(profiles: tuple[ProfileInfo, ...]) -> dict[str, int | None]:
    """Return the appearance card count of every profile keyed by id."""
    return {profile.id: _card_count(profile) for profile in profiles}


def _card_count(profile: ProfileInfo) -> int | None:
    """Return the ``looks.yaml`` list length without validating the cards.

    The catalog only needs the number of cards, so prompts and fonts stay
    unvalidated. A missing file, broken YAML or a value that is not a list is
    logged and reported as ``None``: the profile keeps its place in the
    catalog.
    """
    path = profile.dir / _LOOKS_FILENAME
    try:
        payload: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as ex:
        logger.bind(path=str(path), error=ex, error_type=type(ex).__name__).warning(
            "Не удалось прочитать looks.yaml профиля {}", profile.id
        )
        return None
    items = payload.get("looks") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        logger.bind(path=str(path)).warning(
            "В looks.yaml профиля {} нет списка карточек", profile.id
        )
        return None
    return len(items)


def _settings_step(profile: ProfileInfo) -> StepName:
    """Return the step that owns the goal of a profile."""
    return (
        StepName.UNIQ if profile.method is ProductionMethod.UNIQUEIZATION else StepName.GENERATION
    )


def profile_steps(profile: ProfileInfo) -> tuple[StepName, ...]:
    """Return every production step the declared pipeline runs."""
    return tuple(step for step in StepName if is_applicable(step, profile.pipeline))


def aggregate_settings(
    profile: ProfileInfo,
    by_step: Mapping[StepName, StepSettings],
) -> StepSettings:
    """Join the settings of every pipeline step into the profile view.

    The goal and thresholds belong to the step that owns the profile goal,
    while the mode belongs to the profile as a whole: it is ``auto`` only when
    every applicable step is automatic. Callers pass every applicable step,
    filling a missing stored row with its effective defaults.
    """
    goal = by_step[_settings_step(profile)]
    modes = tuple(by_step[step].mode for step in profile_steps(profile) if step in by_step)
    mode = (
        StepMode.AUTO if modes and all(item is StepMode.AUTO for item in modes) else StepMode.MANUAL
    )
    return replace(goal, mode=mode)


def aggregate_state(states: Mapping[StepName, StepState]) -> StepState:
    """Return the latest trip of any pipeline step, or an empty state."""
    tripped = [state for state in states.values() if state.trip_reason is not None]
    if not tripped:
        return EMPTY_STATE
    return max(tripped, key=lambda state: state.tripped_at or "")


def default_profile_settings(
    profile: ProfileInfo,
    global_config: GeneratorConfig,
) -> StepSettings:
    """Return the aggregate defaults of a profile without stored rows."""
    by_step = {
        step: default_settings(profile.id, step, global_config) for step in profile_steps(profile)
    }
    return aggregate_settings(profile, by_step)


def select_profiles(
    profiles: tuple[ProfileInfo, ...],
    language: str | None,
    niche: str | None,
    profile_type: ProfileType | None = None,
    method: ProductionMethod | None = None,
) -> tuple[ProfileInfo, ...]:
    """Return the profiles that match every filter, in id order."""
    return tuple(
        profile
        for profile in profiles
        if (language is None or profile.language == language)
        and (niche is None or profile.niche == niche)
        and (profile_type is None or profile.profile_type is profile_type)
        and (method is None or profile.method is method)
    )


def _views(
    profiles: tuple[ProfileInfo, ...],
    stock: dict[str, int],
    settings: dict[str, StepSettings],
    states: dict[str, StepState],
    cards: dict[str, int | None],
    *,
    output_dir: Path,
    uniq_output_dir: Path,
    global_config: GeneratorConfig,
) -> tuple[ProfileResponse, ...]:
    """Build API responses for the selected profiles, in id order."""
    return tuple(
        _view(
            profile,
            stock.get(profile.id, 0),
            settings.get(profile.id, default_profile_settings(profile, global_config)),
            states.get(profile.id, EMPTY_STATE),
            cards.get(profile.id),
            output_dir,
            uniq_output_dir,
        )
        for profile in profiles
    )


def _language_options(
    profiles: tuple[ProfileInfo, ...],
) -> tuple[LanguageOption, ...]:
    """Return the languages used by deliverable profiles, by label.

    Service profiles with ``deliverable=0`` never reach the filter: their
    languages would offer a choice that returns no user-facing profile. The
    label comes from the language catalog, not from the static list.
    """
    labels: dict[str, str] = {}
    for profile in profiles:
        if not profile.deliverable:
            continue
        labels.setdefault(
            profile.language,
            profile.language_title or language_label(profile.language),
        )
    return tuple(
        LanguageOption(code=code, label=label)
        for code, label in sorted(labels.items(), key=lambda item: item[1])
    )


def _view(
    profile: ProfileInfo,
    stock: int,
    settings: StepSettings,
    state: StepState,
    cards: int | None,
    output_dir: Path,
    uniq_output_dir: Path,
) -> ProfileResponse:
    """Build the API response of one profile."""
    public_id = profile.public_id
    return ProfileResponse(
        id=public_id,
        canonical_id=public_id,
        legacy_id=profile.id,
        category=profile.category,
        name=profile.name,
        language=profile.language,
        language_label=profile.language_title or language_label(profile.language),
        niche=profile.niche,
        theme=profile.niche,
        title=profile.title,
        summary=profile.summary,
        cards=cards,
        profile_type=profile.profile_type,
        method=profile.method,
        pipeline=profile.pipeline,
        width=profile.width,
        height=profile.height,
        audio=profile.audio,
        content_id=ProfileContentIdSettings(
            max_similarity=profile.content_id.max_similarity,
            max_copy_similarity=profile.content_id.max_copy_similarity,
        ),
        outputs=tuple(
            cast(Literal["video", "photo"], content_type.value)
            for content_type in (ContentType.VIDEO, ContentType.PHOTO)
            if content_type in profile.outputs
        ),
        stock=stock,
        target=settings.target,
        refill_at=settings.refill_at,
        mode=settings.mode,
        trip_reason=state.trip_reason,
        preview_url=f"/api/v1/content/profiles/{public_id}/preview",
        last_run=latest_run(output_dir, profile, uniq_output_dir),
    )


def _production(profile: Any) -> tuple[ProductionStep, ...]:
    """Build the recipe view in declaration order with resolved QA stages."""
    return tuple(
        ProductionStep(
            producer=layer.producer,
            type=cast(Literal["video", "photo"], layer.output.value),
            checks=tuple(
                ProductionCheck(
                    name=name,
                    stage=cast(
                        Literal["source", "final"],
                        production.qa.resolve(name).stage,
                    ),
                )
                for name in layer.checks
            ),
        )
        for layer in profile.production
    )


def _settings(profile: Any, info: ProfileInfo) -> ProfileSettings:
    """Build the safe read-only settings groups of one profile."""
    title = info.delivery.title
    return ProfileSettings(
        video=ProfileVideoSettings(
            width=profile.width,
            height=profile.height,
            frames=profile.frames,
            frames_jitter=profile.frames_jitter,
            fps=profile.fps,
            renderer=profile.renderer,
            image=profile.image,
            audio_tracks=len(profile.audio_tracks),
        ),
        rent=ProfileRentSettings(
            gpu=profile.gpu,
            max_cost=profile.max_cost,
            disk_space=profile.rent.disk_space,
            gpu_ram=profile.rent.gpu_ram,
            inet_down=profile.rent.inet_down,
            inet_up_cost=profile.rent.inet_up_cost,
            inet_down_cost=profile.rent.inet_down_cost,
        ),
        text=ProfileTextSettings(
            font=profile.font.name if profile.font is not None else None,
            footer_font=profile.footer_font.name if profile.footer_font else None,
            negative_prompt=profile.negative_prompt,
            cfg=profile.cfg,
            style=ProfileOverlayStyle(**asdict(profile.style)),
        ),
        delivery=ProfileDeliverySettings(
            title_mode=title.mode.value,
            title=title.value,
            hashtags=info.delivery.hashtags,
        ),
    )
