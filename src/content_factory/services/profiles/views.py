"""Read-side response mappers of generator profiles."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Literal, cast

import yaml

from content_factory.constants import language_label
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.profiles.api import (
    LanguageOption,
    ProductionCheck,
    ProductionStep,
    ProfileContentIdSettings,
    ProfileDeliverySettings,
    ProfileFact,
    ProfileFormatOptions,
    ProfileOverlayStyle,
    ProfileRentSettings,
    ProfileResponse,
    ProfileSettings,
    ProfileTextSettings,
    ProfileVideoSettings,
)
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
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
from content_factory.utils.prompt_library import read_image_cards, read_text_cards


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


_ROLE_NAMES_LOWER = {"video": "видео", "text": "текст", "image": "изображение", "qa": "QA"}
_ROLE_ORDER = ("video", "text", "image", "qa")
_METHOD_NAMES = {
    ProductionMethod.GENERATION: "Генерация",
    ProductionMethod.PROGRAMMATIC: "Программная",
    ProductionMethod.UNIQUEIZATION: "Уникализация",
}
_TYPE_NAMES = {ProfileType.SHORTS: "Шортсы", ProfileType.POSTS: "Посты"}
_BLOCK_SUMMARY = {
    PipelineBlock.GENERATION: "Генерация",
    PipelineBlock.TEXT: "Текст",
    PipelineBlock.ASSEMBLY: "Сборка",
    PipelineBlock.UNIQ: "Уникализация",
    PipelineBlock.QC: "QC",
}
_NICHE_NAMES = {"psychology": "Психология", "dating": "Dating"}
_FORMAT_OPTIONS = ProfileFormatOptions(
    active="Обложка + подпись",
    plan=("Только картинка", "Текст отдельно"),
    note=(
        "Сейчас card/photo всегда делает обложку и подпись; варианты "
        "«только картинка» и «текст отдельно» — задел на будущее."
    ),
)


def _profile_number(profile: ProfileInfo) -> int | None:
    """Return the numeric suffix of a canonical ``profile_<N>`` id."""
    match = re.search(r"profile_([1-9]\d*)$", profile.public_id)
    return int(match.group(1)) if match else None


def _raw_profile_data(profile: ProfileInfo) -> dict[str, Any]:
    """Read safe display metadata from profile.yaml without failing a list view."""
    path = profile.dir / "profile.yaml"
    try:
        payload: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _raw_checks(raw: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    """Return declarative checks from raw profile metadata."""
    checks = raw.get("checks")
    if not isinstance(checks, list):
        return ()
    return tuple(item for item in checks if isinstance(item, dict))


def _raw_producer(raw: Mapping[str, Any]) -> str | None:
    """Return the first declared production producer, if any."""
    production = raw.get("production")
    if not isinstance(production, list) or not production:
        return None
    first = production[0]
    if not isinstance(first, dict):
        return None
    producer = first.get("producer")
    return str(producer) if isinstance(producer, str) and producer else None


def _prompt_counts(
    profile: ProfileInfo, cards: int | None, raw: Mapping[str, Any]
) -> dict[str, int]:
    """Count cards of every prompt role from real profile assets."""
    counts = {"text": 0, "video": 0, "image": 0, "qa": 0}
    if PipelineBlock.TEXT in profile.pipeline:
        try:
            counts["text"] = len(read_text_cards(profile.dir))
        except Exception:
            counts["text"] = 0
    if (
        profile.profile_type is ProfileType.SHORTS
        and profile.method is not ProductionMethod.UNIQUEIZATION
    ):
        counts["video"] = max(0, cards or 0)
    if profile.profile_type is ProfileType.POSTS:
        try:
            counts["image"] = len(read_image_cards(profile.dir))
        except Exception:
            counts["image"] = 0
    custom_checks = [
        item
        for item in _raw_checks(raw)
        if str(item.get("kind", "")) in {"clef", "llm"} and str(item.get("id", "")) != "jade"
    ]
    counts["qa"] = 1 + len(custom_checks)
    return counts


def _prompt_summary(counts: Mapping[str, int]) -> str:
    """Join non-zero role counts in the compact card summary format."""
    return " · ".join(
        f"{_ROLE_NAMES_LOWER[role]} {counts[role]}"
        for role in _ROLE_ORDER
        if counts.get(role, 0) > 0
    )


def _check_summary(profile: ProfileInfo, raw: Mapping[str, Any]) -> str:
    """Build a short list of the checks the profile pipeline runs."""
    parts: list[str] = []
    if profile.method is ProductionMethod.UNIQUEIZATION:
        parts.extend(("uniq_qc", "ffprobe"))
    elif profile.profile_type is ProfileType.SHORTS:
        parts.append("Clef")
    else:
        parts.append("check_image")
    if PipelineBlock.TEXT in profile.pipeline:
        parts.append("Jade")
    if (
        profile.profile_type is ProfileType.SHORTS
        and profile.method is not ProductionMethod.UNIQUEIZATION
        and PipelineBlock.ASSEMBLY in profile.pipeline
    ):
        parts.append("check_video")
    known = {part.lower() for part in parts}
    for item in _raw_checks(raw):
        if str(item.get("kind", "")) not in {"clef", "llm"}:
            continue
        name = str(item.get("id", ""))
        if name and name.lower() not in known and name.lower() != "jade":
            parts.append(name)
            known.add(name.lower())
    return " · ".join(parts)


def _detail_prompt_summary(profile: ProfileInfo, counts: Mapping[str, int]) -> str:
    """Join prompt counts of every applicable role for the detail overview."""
    if profile.profile_type is ProfileType.POSTS:
        roles: tuple[str, ...] = ("text", "image", "qa")
    elif profile.method is ProductionMethod.UNIQUEIZATION:
        roles = ("text", "qa")
    else:
        roles = ("video", "text", "qa")
    return " · ".join(f"{_ROLE_NAMES_LOWER[role]} {counts.get(role, 0)}" for role in roles)


def _detail_check_summary(profile: ProfileInfo, raw: Mapping[str, Any]) -> str:
    """Build the full check copy shown in the profile overview."""
    parts: list[str] = []
    if profile.method is ProductionMethod.UNIQUEIZATION:
        parts.append("uniq_qc (контракт, sha256, ffprobe, lease)")
    elif profile.profile_type is ProfileType.SHORTS:
        parts.append("Clef FrameChecker")
    else:
        parts.append("check_image")
    if PipelineBlock.TEXT in profile.pipeline:
        parts.append("Jade ≥ 80")
    if (
        profile.profile_type is ProfileType.SHORTS
        and profile.method is not ProductionMethod.UNIQUEIZATION
        and PipelineBlock.ASSEMBLY in profile.pipeline
    ):
        parts.append("check_video")
    known = {part.split()[0].lower() for part in parts}
    for item in _raw_checks(raw):
        if str(item.get("kind", "")) not in {"clef", "llm"}:
            continue
        name = str(item.get("id", ""))
        if name and name.lower() not in known and name.lower() != "jade":
            parts.append(name)
            known.add(name.lower())
    return " · ".join(parts)


def _pipeline_summary(profile: ProfileInfo) -> str:
    """Join the declared pipeline blocks with arrows."""
    labels: list[str] = []
    for block in profile.pipeline:
        if (
            block is PipelineBlock.GENERATION
            and profile.profile_type is ProfileType.POSTS
            and profile.method is ProductionMethod.PROGRAMMATIC
        ):
            labels.append("Карточка")
        else:
            labels.append(_BLOCK_SUMMARY[block])
    return " → ".join(labels)


def _flow(profile: ProfileInfo) -> tuple[str, ...]:
    """Build the human pipeline flow shown in the overview."""
    steps: list[str] = []
    if profile.method is ProductionMethod.UNIQUEIZATION:
        if PipelineBlock.UNIQ in profile.pipeline:
            steps.append("Уникализация")
        if PipelineBlock.QC in profile.pipeline:
            steps.append("QC копии")
        if PipelineBlock.TEXT in profile.pipeline:
            steps.extend(("Текст", "QA текста (Jade)"))
        if PipelineBlock.ASSEMBLY in profile.pipeline:
            steps.append("Сборка")
        return tuple(steps)
    if profile.profile_type is ProfileType.POSTS:
        if PipelineBlock.GENERATION in profile.pipeline:
            steps.extend(("Карточка", "QA изображения"))
        if PipelineBlock.TEXT in profile.pipeline:
            steps.extend(("Текст", "QA текста (Jade)"))
        if PipelineBlock.ASSEMBLY in profile.pipeline:
            steps.append("Сборка поста")
        return tuple(steps)
    if PipelineBlock.GENERATION in profile.pipeline:
        steps.extend(("Генерация", "QA видео (Clef)"))
    if PipelineBlock.TEXT in profile.pipeline:
        steps.extend(("Текст", "QA текста (Jade)"))
    if PipelineBlock.ASSEMBLY in profile.pipeline:
        steps.extend(("Сборка", "Названия"))
    return tuple(steps)


def _audio_label(profile: ProfileInfo, raw: Mapping[str, Any]) -> str:
    """Describe where audio comes from: profile assets, source or none."""
    if profile.method is ProductionMethod.UNIQUEIZATION:
        return "из исходника"
    if not profile.audio:
        return "нет"
    if str(raw.get("audio_dir") or "") == "audio_approved":
        return "да · audio_approved"
    return "да"


def _method_fact(profile: ProfileInfo, raw: Mapping[str, Any]) -> str:
    """Describe the production method together with its engine or producer."""
    base = _METHOD_NAMES[profile.method]
    if profile.method is ProductionMethod.GENERATION:
        producer = _raw_producer(raw)
        return f"{base} · {'Vast' if producer in (None, 'vast') else producer}"
    if profile.method is ProductionMethod.PROGRAMMATIC:
        producer = _raw_producer(raw)
        if producer == "card" and profile.profile_type is ProfileType.POSTS:
            producer = "card/photo"
        default_producer = "script" if profile.profile_type is ProfileType.SHORTS else "card/photo"
        return f"{base} · {producer or default_producer}"
    return f"{base} · {profile.engine_profile or 'uniq'}"


def _facts(
    profile: ProfileInfo,
    raw: Mapping[str, Any],
    *,
    audio_label: str,
    prompt_summary: str,
    check_summary: str,
) -> tuple[ProfileFact, ...]:
    """Build the overview parameter list from the real profile contract."""
    rows: list[tuple[str, str]] = [
        (
            "Тип",
            f"{_TYPE_NAMES[profile.profile_type]} · "
            f"{'видео' if profile.profile_type is ProfileType.SHORTS else 'фото'}",
        ),
        ("Способ", _method_fact(profile, raw)),
        (
            "Язык",
            f"{profile.language_title or language_label(profile.language)} "
            f"({profile.language.upper()})",
        ),
        (
            "Тематика",
            _NICHE_NAMES.get(profile.niche, profile.niche.replace("_", " ").capitalize()),
        ),
        ("Аудио", audio_label),
    ]
    title_mode = profile.delivery.title.mode.value
    hashtags = len(profile.delivery.hashtags)
    if title_mode != "none" or hashtags:
        rows.append(("Выдача", f"title: {title_mode} · hashtags: {hashtags}"))
    if profile.profile_type is ProfileType.POSTS:
        rows.append(("Формат", "обложка + подпись (JSON)"))
    rows.append(("Промпты", prompt_summary or "—"))
    rows.append(("Проверки", check_summary or "—"))
    return tuple(ProfileFact(label=label, value=value) for label, value in rows)


def _default_role(counts: Mapping[str, int]) -> str:
    """Pick the default prompt role: video for video profiles, else text."""
    for role in ("video", "text", "image", "qa"):
        if counts.get(role, 0) > 0:
            return role
    return "text"


def _extras(
    profile: ProfileInfo,
    stock: int,
    settings: StepSettings,
    cards: int | None,
) -> dict[str, Any]:
    """Build additive display fields of one profile list or detail row."""
    raw = _raw_profile_data(profile)
    counts = _prompt_counts(profile, cards, raw)
    prompt_summary = _prompt_summary(counts)
    check_summary = _check_summary(profile, raw)
    audio_label = _audio_label(profile, raw)
    return {
        "number": _profile_number(profile),
        "deliverable": profile.deliverable,
        "audio_label": audio_label,
        "stock_summary": f"{stock} / {settings.target}",
        "prompt_summary": prompt_summary,
        "check_summary": check_summary,
        "pipeline_summary": _pipeline_summary(profile),
        "facts": _facts(
            profile,
            raw,
            audio_label=audio_label,
            prompt_summary=_detail_prompt_summary(profile, counts),
            check_summary=_detail_check_summary(profile, raw),
        ),
        "flow": _flow(profile),
        "format_options": (_FORMAT_OPTIONS if profile.profile_type is ProfileType.POSTS else None),
        "default_role": _default_role(counts),
        "yt": None,
    }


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
        **_extras(profile, stock, settings, cards),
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
