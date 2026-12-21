"""Read-side response mappers of generator profiles."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

import yaml
from loguru import logger

from content_factory.constants import language_label
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.generator.jade import PASS_SCORE
from content_factory.schemas.profiles.api import (
    LanguageOption,
    ProductionCheck,
    ProductionStep,
    ProfileContentIdSettings,
    ProfileDeliverySettings,
    ProfileFact,
    ProfileFormatOptions,
    ProfileOverlayStyle,
    ProfileRecipe,
    ProfileRecipeCheck,
    ProfileRecipeStep,
    ProfileRecipeVariant,
    ProfileRentSettings,
    ProfileResponse,
    ProfileSettings,
    ProfileTextSettings,
    ProfileVideoSettings,
)
from content_factory.schemas.profiles.checks import ProfileCheck
from content_factory.schemas.profiles.delivery import TitleMode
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
from content_factory.services.cubes.recipe import plan_variants
from content_factory.services.profiles.prompt_store import load_profile_checks
from content_factory.services.profiles.prompts import profile_prompt_counts
from content_factory.services.profiles.reports import latest_run
from content_factory.utils.profile_checks import read_profile_checks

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


def _prompt_counts(profile: ProfileInfo) -> dict[str, int]:
    """Count prompt role cards with the same database builder as the prompts API."""
    data_dir = profile.dir.parents[2]
    try:
        return profile_prompt_counts(data_dir, profile.id)
    except (ProfileError, OSError) as ex:
        logger.bind(profile=profile.id, error=ex).warning(
            "Не удалось посчитать карточки промптов профиля {}", profile.id
        )
        return {"text": 0, "video": 0, "image": 0, "qa": 0}


def _prompt_summary(counts: Mapping[str, int]) -> str:
    """Join non-zero role counts in the compact card summary format."""
    return " · ".join(
        f"{_ROLE_NAMES_LOWER[role]} {counts[role]}"
        for role in _ROLE_ORDER
        if counts.get(role, 0) > 0
    )


@dataclass(frozen=True, slots=True)
class _DeclaredCheck:
    """Safe copy of an enabled declarative profile check."""

    id: str
    name: str
    kind: str
    stage: str


@dataclass(frozen=True, slots=True)
class _CheckContext:
    """Recipe QA names, enabled declared checks and Jade overrides."""

    layer_qa: tuple[str, ...]
    checks: tuple[_DeclaredCheck, ...]
    jade: Any | None


def _load_profile_for_view(profile: ProfileInfo) -> Any | None:
    """Load a profile for its recipe view, falling back to safe raw YAML."""
    root = profile.dir.parent.parent
    try:
        if profile.method is ProductionMethod.UNIQUEIZATION:
            from content_factory.services.generator import load_uniq_profile

            return load_uniq_profile(profile.id, root)
        from content_factory.services.generator import load_profile

        return load_profile(profile.id, root)
    except Exception:
        return None


def _raw_layer_checks(raw: Mapping[str, Any]) -> tuple[str, ...]:
    """Return declared QA names of raw production layers in order."""
    production_raw = raw.get("production")
    if not isinstance(production_raw, list):
        return ()
    names: list[str] = []
    for item in production_raw:
        if not isinstance(item, Mapping):
            continue
        qa = item.get("qa")
        if not isinstance(qa, list):
            continue
        for name in qa:
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
    return tuple(names)


def _raw_jade(raw: Mapping[str, Any]) -> Any | None:
    """Return safe Jade overrides from raw profile.yaml when loading failed."""
    value = raw.get("jade")
    if not isinstance(value, Mapping):
        return None
    pass_score = value.get("pass_score")
    if (
        isinstance(pass_score, bool)
        or not isinstance(pass_score, int)
        or not 0 <= pass_score <= 100
    ):
        pass_score = PASS_SCORE
    floors = value.get("floors")
    return SimpleNamespace(
        pass_score=pass_score,
        floors=floors if isinstance(floors, Mapping) else {},
        model=None,
        rubric=None,
    )


def _stored_declared_checks(profile: ProfileInfo) -> tuple[_DeclaredCheck, ...]:
    """Return enabled declarative checks stored in the database of a profile."""
    data_dir = profile.dir.parents[2]
    try:
        records = load_profile_checks(data_dir, profile.canonical_id or profile.id)
    except Exception:
        return ()
    return tuple(
        _DeclaredCheck(
            id=str(getattr(check, "check_id", "")),
            name=str(getattr(check, "name", None) or getattr(check, "check_id", "")),
            kind=str(getattr(check, "kind", "")),
            stage=str(getattr(check, "stage", "")),
        )
        for check in records
        if getattr(check, "check_id", "") and getattr(check, "enabled", True) is not False
    )


def _check_context(profile: ProfileInfo) -> tuple[Mapping[str, Any], _CheckContext]:
    """Read recipe checks from the database and Jade settings from loaded YAML."""
    raw = _raw_profile_data(profile)
    loaded = _load_profile_for_view(profile)
    stored = _stored_declared_checks(profile)
    if loaded is None:
        return raw, _CheckContext(
            layer_qa=_raw_layer_checks(raw),
            checks=stored,
            jade=_raw_jade(raw),
        )
    layers = getattr(loaded, "production", ()) or ()
    layer_qa = tuple(
        str(name).strip()
        for layer in layers
        for name in (getattr(layer, "checks", ()) or ())
        if str(name).strip()
    )
    return raw, _CheckContext(
        layer_qa=layer_qa,
        checks=stored,
        jade=getattr(loaded, "jade", None),
    )


def _layer_contract(
    name: str,
    jade: Any | None,
) -> tuple[str, str, str] | None:
    """Resolve one recipe QA name into its contract id, name and stage."""
    canonical = {"mp4": "check_video", "image": "check_image"}.get(name, name)
    try:
        resolved = production.qa.resolve(name)
        contract = production.metadata.check_contract(
            canonical,
            jade=jade,
            with_context=False,
        )
    except ProfileError:
        return None
    return contract.id, contract.name, resolved.stage


def _short_contract_name(canonical_id: str, contract_name: str) -> str:
    """Return the compact check name used by the card summary."""
    if canonical_id == "clef":
        return "Clef"
    if canonical_id == "jade":
        return "Jade"
    return contract_name


def _jade_threshold(jade: Any | None) -> int:
    """Return the effective Jade pass score from its contract."""
    try:
        contract = production.metadata.check_contract(
            "jade",
            jade=jade,
            with_context=False,
        )
    except ProfileError:
        return PASS_SCORE
    return contract.pass_score if contract.pass_score is not None else PASS_SCORE


def _append_check(
    seen: set[str],
    short: list[str],
    detail: list[str],
    key: str,
    short_name: str,
    detail_name: str,
) -> None:
    """Append one check to both lists unless it is already present."""
    if key in seen:
        return
    seen.add(key)
    short.append(short_name)
    detail.append(detail_name)


def _append_layer_checks(
    context: _CheckContext,
    stage: str | None,
    jade_detail: str,
    seen: set[str],
    short: list[str],
    detail: list[str],
) -> None:
    """Append recipe QA checks of one stage; ``None`` accepts every stage."""
    for qa_name in context.layer_qa:
        resolved = _layer_contract(qa_name, context.jade)
        if resolved is None or (stage is not None and resolved[2] != stage):
            continue
        canonical_id, contract_name, _resolved_stage = resolved
        if canonical_id == "jade":
            _append_check(seen, short, detail, "jade", "Jade", jade_detail)
        else:
            _append_check(
                seen,
                short,
                detail,
                canonical_id.lower(),
                _short_contract_name(canonical_id, contract_name),
                contract_name,
            )


def _append_declared_checks(
    context: _CheckContext,
    block: PipelineBlock,
    seen: set[str],
    short: list[str],
    detail: list[str],
) -> None:
    """Append enabled declarative checks that belong to one pipeline block."""
    for check in context.checks:
        if production.metadata.check_block_for_stage(check.stage) is block:
            _append_check(seen, short, detail, check.id.lower(), check.id, check.name)


def _append_uniq_qc(
    profile: ProfileInfo,
    seen: set[str],
    short: list[str],
    detail: list[str],
) -> None:
    """Append the uniq QC engine contract when a uniq profile reaches QC."""
    if profile.method is not ProductionMethod.UNIQUEIZATION or "uniq_qc" in seen:
        return
    try:
        contract = production.metadata.check_contract("uniq_qc", with_context=False)
    except ProfileError:
        return
    seen.add("uniq_qc")
    short.extend((contract.id, contract.engine or "ffprobe"))
    detail.append("uniq_qc (контракт, sha256, ffprobe, lease)")


def _check_lines(
    profile: ProfileInfo,
    context: _CheckContext,
) -> tuple[list[str], list[str]]:
    """Build compact and detailed check lists from real contracts."""
    short: list[str] = []
    detail: list[str] = []
    seen: set[str] = set()
    jade_detail = f"Jade ≥ {_jade_threshold(context.jade)}"
    for block in profile.pipeline:
        if block is PipelineBlock.GENERATION:
            stage = None if profile.profile_type is ProfileType.POSTS else production.QA_SOURCE
            _append_layer_checks(context, stage, jade_detail, seen, short, detail)
        elif block is PipelineBlock.TEXT:
            _append_check(seen, short, detail, "jade", "Jade", jade_detail)
        elif block is PipelineBlock.ASSEMBLY:
            if profile.method is not ProductionMethod.UNIQUEIZATION:
                _append_layer_checks(
                    context,
                    production.QA_FINAL,
                    jade_detail,
                    seen,
                    short,
                    detail,
                )
        elif block is PipelineBlock.QC:
            _append_uniq_qc(profile, seen, short, detail)
        _append_declared_checks(context, block, seen, short, detail)
    return short, detail


def _check_summary(profile: ProfileInfo, context: _CheckContext) -> str:
    """Build a short list of the checks the real profile pipeline runs."""
    short, _detail = _check_lines(profile, context)
    return " · ".join(short)


def _detail_prompt_summary(profile: ProfileInfo, counts: Mapping[str, int]) -> str:
    """Join prompt counts of every applicable role for the detail overview."""
    if profile.profile_type is ProfileType.POSTS:
        roles: tuple[str, ...] = ("text", "image", "qa")
    elif profile.method is ProductionMethod.UNIQUEIZATION:
        roles = ("text", "qa")
    else:
        roles = ("video", "text", "qa")
    return " · ".join(f"{_ROLE_NAMES_LOWER[role]} {counts.get(role, 0)}" for role in roles)


def _detail_check_summary(profile: ProfileInfo, context: _CheckContext) -> str:
    """Build the full check copy shown in the profile overview."""
    _short, detail = _check_lines(profile, context)
    return " · ".join(detail)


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


def _source_check_labels(context: _CheckContext) -> list[str]:
    """Return compact names of enabled source-stage QA checks."""
    labels: list[str] = []
    seen: set[str] = set()
    for qa_name in context.layer_qa:
        resolved = _layer_contract(qa_name, context.jade)
        if resolved is None:
            continue
        canonical_id, contract_name, stage = resolved
        if stage != production.qa.QA_SOURCE:
            continue
        label = _short_contract_name(canonical_id, contract_name)
        if label not in seen:
            seen.add(label)
            labels.append(label)
    for check in context.checks:
        if production.metadata.check_block_for_stage(check.stage) is not PipelineBlock.GENERATION:
            continue
        label = check.name or check.id
        if label not in seen:
            seen.add(label)
            labels.append(label)
    return labels


def _has_photo_check(context: _CheckContext) -> bool:
    """Return whether the photo recipe declares its image QA check."""
    for qa_name in context.layer_qa:
        resolved = _layer_contract(qa_name, context.jade)
        if resolved is not None and resolved[0] == "check_image":
            return True
    return False


def _flow(profile: ProfileInfo, context: _CheckContext) -> tuple[str, ...]:
    """Build the honest pipeline flow of the profile from its real checks."""
    steps: list[str] = []
    if profile.method is ProductionMethod.UNIQUEIZATION:
        for block in profile.pipeline:
            if block is PipelineBlock.UNIQ:
                steps.append("Уникализация")
            elif block is PipelineBlock.QC:
                steps.append("QC копии")
            elif block is PipelineBlock.TEXT:
                steps.extend(("Текст", "QA текста (Jade)"))
            elif block is PipelineBlock.ASSEMBLY:
                steps.append("Сборка")
        return tuple(steps)
    for block in profile.pipeline:
        if block is PipelineBlock.GENERATION:
            if profile.profile_type is ProfileType.POSTS:
                steps.append("Карточка")
                if _has_photo_check(context):
                    steps.append("QA изображения")
            else:
                steps.append("Генерация")
                source_labels = _source_check_labels(context)
                if source_labels:
                    steps.append(f"QA видео ({', '.join(source_labels)})")
        elif block is PipelineBlock.TEXT:
            steps.extend(("Текст", "QA текста (Jade)"))
        elif block is PipelineBlock.ASSEMBLY:
            if profile.profile_type is ProfileType.POSTS:
                steps.append("Сборка поста")
            else:
                steps.append("Сборка")
                if profile.delivery.title.mode is TitleMode.GENERATED:
                    steps.append("Названия")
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
    raw, context = _check_context(profile)
    counts = _prompt_counts(profile)
    prompt_summary = _prompt_summary(counts)
    check_summary = _check_summary(profile, context)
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
            check_summary=_detail_check_summary(profile, context),
        ),
        "flow": _flow(profile, context),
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
        multi_channel=profile.multi_channel,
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


_PROMPT_PARAM_KEYS = frozenset(
    {"prompt", "prompts", "rubric", "questions", "criteria_prompts", "prompt_template"}
)
_CONTRACT_CHECK_ALIASES = {"mp4": "check_video", "image": "check_image"}


def _safe_check_params(params: Mapping[str, object]) -> dict[str, Any]:
    """Drop prompt-like keys and keep only secret-free parameters for display."""
    return {
        str(key): value
        for key, value in params.items()
        if str(key).strip().lower() not in _PROMPT_PARAM_KEYS
    }


def _recipe_check_rules(check: ProfileCheck) -> tuple[str, ...]:
    """Explain why a recipe check rejects an item without exposing its prompts."""
    canonical = _CONTRACT_CHECK_ALIASES.get(check.id, check.id)
    try:
        contract = production.metadata.check_contract(canonical, with_context=False)
    except ProfileError:
        contract = None
    if contract is not None and contract.rules:
        return tuple(str(rule) for rule in contract.rules)
    rules: list[str] = []
    if check.description:
        rules.append(check.description)
    if check.criteria:
        rules.append("критерии: " + ", ".join(check.criteria))
    if check.thresholds:
        rules.append(
            "пороги: "
            + ", ".join(f"{key} ≥ {value:g}" for key, value in sorted(check.thresholds.items()))
        )
    if check.floors:
        rules.append(
            "минимумы: "
            + ", ".join(f"{key} ≥ {value}" for key, value in sorted(check.floors.items()))
        )
    if check.pass_score is not None:
        rules.append(f"проходной балл ≥ {check.pass_score}")
    if not rules:
        rules.append(
            f"отказ проверки {check.name or check.id} ({check.kind}, стадия {check.stage})"
        )
    return tuple(rules)


def _recipe_check_view(check: ProfileCheck) -> ProfileRecipeCheck:
    """Project one validated check into the read-only recipe DTO."""
    name = check.name or check.id
    return ProfileRecipeCheck(
        id=check.id,
        name=name,
        kind=check.kind,
        stage=check.stage,
        enabled=check.enabled,
        description=check.description,
        params=_safe_check_params(check.params),
        thresholds=dict(check.thresholds),
        floors=dict(check.floors),
        pass_score=check.pass_score,
        artifact=check.artifact,
        model=check.model,
        reasoning_effort=check.reasoning_effort,
        frames=check.param_frames,
        attempts=check.param_attempts,
        timeout_seconds=check.param_timeout,
        criteria=tuple(check.criteria),
        rules=_recipe_check_rules(check),
    )


def _stored_check(record: Any) -> ProfileCheck:
    """Convert one stored check row into the validated check descriptor shape."""
    return ProfileCheck(
        id=str(record.check_id),
        kind=str(record.kind),
        enabled=bool(record.enabled),
        stage=str(record.stage),
        params=dict(record.params or {}),
        artifact=record.artifact,
        thresholds=dict(record.thresholds or {}),
        prompt=record.prompt,
        questions=dict(record.questions or {}),
        rubric=record.rubric,
        criteria=tuple(record.criteria or ()),
        criteria_prompts=dict(record.criteria_prompts or {}),
        floors=dict(record.floors or {}),
        pass_score=record.pass_score,
        model=record.model,
        reasoning_effort=record.reasoning_effort,
        frames=record.frames,
        attempts=record.attempts,
        timeout_seconds=record.timeout_seconds,
        name=record.name,
        description=record.description,
    )


def recipe_view(
    info: ProfileInfo,
    loaded: Any,
    *,
    data_dir: Path,
) -> ProfileRecipe | None:
    """Build the read-only variant plan and checks of a recipe profile.

    Returns ``None`` for legacy profiles, whose ``production`` layers stay
    unchanged. Recipe profiles expose the ordered dry-run plan and safe check
    metadata from the profile YAML and stored check rows, without prompt texts.
    """
    variants = tuple(getattr(loaded, "variants", ()) or ())
    if not variants:
        return None
    from content_factory.services.steps.catalog import read_profile_data

    plans = plan_variants(variants)
    variant_views = tuple(
        ProfileRecipeVariant(
            id=plan.variant_id,
            type=plan.type,
            steps=tuple(
                ProfileRecipeStep(id=step.id, cube=step.cube, work_type=step.work_type)
                for step in plan.steps
            ),
        )
        for plan in plans
    )
    raw = read_profile_data(info)
    declared = read_profile_checks(raw, info.id, directory=info.dir)
    stored = tuple(
        _stored_check(record) for record in load_profile_checks(data_dir, info.public_id)
    )
    checks: list[ProfileRecipeCheck] = []
    seen: set[str] = set()
    for check in (*declared, *stored):
        if check.id in seen:
            continue
        seen.add(check.id)
        checks.append(_recipe_check_view(check))
    return ProfileRecipe(variants=variant_views, checks=tuple(checks))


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
