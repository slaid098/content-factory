"""Read-side response mappers of generator profiles."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal, cast

from content_factory.constants import LANGUAGE_LABELS, language_label
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.profiles.api import (
    LanguageOption,
    ProductionCheck,
    ProductionStep,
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
    StepName,
    StepSettings,
    StepState,
    default_settings,
)
from content_factory.services import production
from content_factory.services.profiles.reports import latest_run


def settings_step(profile: ProfileInfo) -> StepName:
    """Return the step that owns the goal of a profile."""
    return (
        StepName.UNIQ if profile.method is ProductionMethod.UNIQUEIZATION else StepName.GENERATION
    )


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
            settings.get(
                profile.id,
                default_settings(profile.id, settings_step(profile), global_config),
            ),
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
    """Return the curated catalog plus profile codes outside it, by label."""
    labels = dict(LANGUAGE_LABELS)
    for profile in profiles:
        labels.setdefault(profile.language, language_label(profile.language))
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
    return ProfileResponse(
        id=profile.id,
        category=profile.category,
        name=profile.name,
        language=profile.language,
        language_label=language_label(profile.language),
        niche=profile.niche,
        title=profile.title,
        summary=profile.summary,
        cards=cards,
        profile_type=profile.profile_type,
        method=profile.method,
        pipeline=profile.pipeline,
        width=profile.width,
        height=profile.height,
        audio=profile.audio,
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
        preview_url=f"/api/v1/content/profiles/{profile.category}/{profile.name}/preview",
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
