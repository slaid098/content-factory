"""Profile step settings, counters and preview orchestration."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from loguru import logger

from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.profile_text import list_checks as read_profile_checks
from content_factory.db.steps import get_settings as read_step_settings
from content_factory.db.steps import get_state
from content_factory.db.stock import count_ready
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.profiles.api import (
    ProfileDetailResponse,
    ProfileResponse,
    ProfilesResponse,
    ProfileUpdateRequest,
)
from content_factory.schemas.profiles.preview import ProfilePreview
from content_factory.schemas.profiles.registry import (
    ProductionMethod,
    ProfileInfo,
    ProfileType,
    content_type_of,
)
from content_factory.schemas.steps.settings import (
    EMPTY_STATE,
    StepName,
    StepSettings,
    StepState,
    default_settings,
)
from content_factory.services.generator import load_profile, load_uniq_profile
from content_factory.services.production import metadata as production_metadata
from content_factory.services.profiles.preview import profile_preview
from content_factory.services.profiles.prompts import (
    read_profile_prompts,
    write_card_prompt,
    write_prompt_template,
    write_text_prompt,
)
from content_factory.services.profiles.refill import decide_refill
from content_factory.services.profiles.registry import (
    get_profile,
    is_safe_profile_id,
    list_profiles,
)
from content_factory.services.profiles.settings import (
    read_settings,
    updated_settings,
    write_settings,
)
from content_factory.services.profiles.titles import title_policy
from content_factory.services.profiles.views import (
    _language_options,
    _production,
    _settings,
    _view,
    _views,
    aggregate_settings,
    aggregate_state,
    default_profile_settings,
    profile_steps,
    select_profiles,
)
from content_factory.services.stock import sync_stock

if TYPE_CHECKING:
    from content_factory.db.connection import Connection

_LOOKS_FILENAME = "looks.yaml"


def list_profile_views(
    data_dir: Path,
    *,
    output_dir: Path,
    uniq_output_dir: Path | None = None,
    global_config: GeneratorConfig,
    language: str | None = None,
    niche: str | None = None,
    profile_type: ProfileType | None = None,
    method: ProductionMethod | None = None,
) -> tuple[ProfileResponse, ...]:
    """Return registry profiles with stock and method step settings.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        output_dir: ``generator.output_dir`` of the generator settings.
        uniq_output_dir: ``generator.uniq_output_dir``; falls back to
            *output_dir*.
        global_config: Global target and refill threshold.
        language: Exact language code to keep, or ``None`` for every profile.
        niche: Exact niche to keep, or ``None`` for every profile.
        profile_type: Exact profile type to keep, or ``None`` for all.
        method: Exact production method to keep, or ``None`` for all.

    Returns:
        Matching profiles in id order; an empty tuple when none match.
    """
    profiles = list_profiles(data_dir)
    selected = select_profiles(profiles, language, niche, profile_type, method)
    stock, settings, states = _counters(data_dir, selected, global_config)
    return _views(
        selected,
        stock,
        settings,
        states,
        _cards(selected),
        output_dir=output_dir,
        uniq_output_dir=uniq_output_dir or output_dir,
        global_config=global_config,
    )


def list_profiles_response(
    data_dir: Path,
    *,
    output_dir: Path,
    uniq_output_dir: Path | None = None,
    global_config: GeneratorConfig,
    language: str | None = None,
    niche: str | None = None,
    profile_type: ProfileType | None = None,
    method: ProductionMethod | None = None,
) -> ProfilesResponse:
    """Return the filtered profile list with its filter catalog.

    ``languages`` and ``niches`` describe every registry profile, while
    ``total`` counts them before filtering, so the client keeps the filter
    options even when the filtered list is empty.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        output_dir: ``generator.output_dir`` of the generator settings.
        uniq_output_dir: ``generator.uniq_output_dir``; falls back to
            *output_dir*.
        global_config: Global target and refill threshold.
        language: Exact language code to keep, or ``None`` for every profile.
        niche: Exact niche to keep, or ``None`` for every profile.
        profile_type: Exact profile type to keep, or ``None`` for all.
        method: Exact production method to keep, or ``None`` for all.

    Returns:
        The matching profile views and the unfiltered catalog.
    """
    profiles = list_profiles(data_dir)
    selected = select_profiles(profiles, language, niche, profile_type, method)
    stock, settings, states = _counters(data_dir, selected, global_config)
    return ProfilesResponse(
        profiles=_views(
            selected,
            stock,
            settings,
            states,
            _cards(selected),
            output_dir=output_dir,
            uniq_output_dir=uniq_output_dir or output_dir,
            global_config=global_config,
        ),
        languages=_language_options(profiles),
        niches=tuple(sorted({profile.niche for profile in profiles if profile.deliverable})),
        total=len(profiles),
    )


def get_profile_view(
    data_dir: Path,
    profile_id: str,
    *,
    output_dir: Path,
    uniq_output_dir: Path | None = None,
    global_config: GeneratorConfig,
) -> ProfileResponse:
    """Return one profile with stock and method step settings.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        output_dir: ``generator.output_dir`` of the generator settings.
        uniq_output_dir: ``generator.uniq_output_dir``; falls back to
            *output_dir*.
        global_config: Global target and refill threshold.

    Raises:
        ProfileError: The id is unsafe, the profile is missing or malformed.
    """
    profile = get_profile(data_dir, profile_id)
    stock, settings, states = _counters(data_dir, (profile,), global_config)
    return _view(
        profile,
        stock.get(profile.id, 0),
        settings.get(profile.id, default_profile_settings(profile, global_config)),
        states.get(profile.id, EMPTY_STATE),
        _card_count(profile),
        output_dir,
        uniq_output_dir or output_dir,
    )


def get_profile_detail(
    data_dir: Path,
    profile_id: str,
    *,
    output_dir: Path,
    uniq_output_dir: Path | None = None,
    global_config: GeneratorConfig,
) -> ProfileDetailResponse:
    """Return one profile with its stock, recipe and safe settings.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        output_dir: ``generator.output_dir`` of the generator settings.
        uniq_output_dir: ``generator.uniq_output_dir``; falls back to
            *output_dir*.
        global_config: Global target and refill threshold.

    Returns:
        The profile view with every production step and settings group.

    Raises:
        ProfileError: The id is unsafe, the profile is missing or malformed.
    """
    info = get_profile(data_dir, profile_id)
    stock, settings, states = _counters(data_dir, (info,), global_config)
    view = _view(
        info,
        stock.get(info.id, 0),
        settings.get(info.id, default_profile_settings(info, global_config)),
        states.get(info.id, EMPTY_STATE),
        _card_count(info),
        output_dir,
        uniq_output_dir or output_dir,
    )
    loaded = _load_profile(info, data_dir)
    step_map = _profile_step_map(info, data_dir, global_config)
    db_checks = _profile_db_checks(info, data_dir)
    stages = production_metadata.profile_pipeline(
        info,
        loaded,
        step_map,
        global_config=global_config,
        profile_checks=db_checks,
    )
    blocks = tuple(info.pipeline)
    base = view.model_dump()
    base.pop("pipeline", None)
    return ProfileDetailResponse(
        **base,
        pipeline=blocks,
        pipeline_blocks=blocks,
        stages=stages,
        pipeline_stages=stages,
        production=_production(loaded),
        settings=_settings(loaded, info),
    )


def update_profile_settings(
    data_dir: Path,
    profile_id: str,
    payload: ProfileUpdateRequest,
    *,
    output_dir: Path,
    uniq_output_dir: Path | None = None,
    global_config: GeneratorConfig,
    now: datetime | None = None,
) -> ProfileResponse:
    """Apply a partial update of the per-profile method step settings.

    A missing field keeps its value. The resulting pair must satisfy
    ``0 <= target <= 1000`` and, for a positive target,
    ``0 <= refill_at < target``; ``target = 0`` requires ``refill_at = 0``.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        payload: Fields to change; absent fields stay untouched.
        output_dir: ``generator.output_dir`` of the generator settings.
        uniq_output_dir: ``generator.uniq_output_dir``; falls back to
            *output_dir*.
        global_config: Global target and refill threshold.
        now: Moment of the change; defaults to UTC now.

    Returns:
        The profile with the stored settings and its current stock.

    Raises:
        ProfileError: The id is unsafe, the profile is missing or malformed.
        ProfileValidationError: The effective pair is out of range.
        ProfileStorageError: The settings cannot be read or written.
    """
    profile = get_profile(data_dir, profile_id)
    moment = now or datetime.now(UTC)
    current = read_settings(data_dir, profile.id, global_config, profile)
    updated = updated_settings(payload, current)
    write_settings(data_dir, updated, moment)
    stock, settings, states = _counters(data_dir, (profile,), global_config)
    return _view(
        profile,
        stock.get(profile.id, 0),
        settings.get(profile.id, updated),
        states.get(profile.id, EMPTY_STATE),
        _card_count(profile),
        output_dir,
        uniq_output_dir or output_dir,
    )


def preview_for_profile(data_dir: Path, profile_id: str) -> ProfilePreview | None:
    """Return the preview of one profile: a video frame or its newest photo.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.

    Returns:
        The preview file with its media type, or ``None`` when the profile has
        neither a video nor a photo.

    Raises:
        ProfileError: The id is unsafe, the profile is missing or malformed.
        ProfilePreviewError: ffprobe or ffmpeg cannot build the video preview.
    """
    return profile_preview(data_dir, get_profile(data_dir, profile_id))


def _profile_step_map(
    info: ProfileInfo,
    data_dir: Path,
    global_config: GeneratorConfig,
) -> dict[StepName, StepSettings]:
    """Return effective settings of every step of one profile."""
    defaults = {
        step: default_settings(info.id, step, global_config) for step in profile_steps(info)
    }
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError):
        return defaults
    try:
        return {
            step: read_step_settings(connection, info.id, step, global_config)
            for step in profile_steps(info)
        }
    except DatabaseError:
        return defaults
    finally:
        connection.close()


def _profile_db_checks(info: ProfileInfo, data_dir: Path) -> tuple[object, ...]:
    """Return every stored declarative check of one profile.

    A database failure yields an empty list so the detail endpoint keeps the
    recipe checks available instead of failing the whole profile.
    """
    db_path = data_dir / DB_DIR / DB_FILENAME
    try:
        connection = connect(db_path)
    except (OSError, DatabaseError):
        return ()
    try:
        return tuple(
            read_profile_checks(connection, info.canonical_id or info.id, enabled_only=False)
        )
    except DatabaseError:
        return ()
    finally:
        connection.close()


def _load_profile(info: ProfileInfo, data_dir: Path) -> object:
    """Load a profile with the loader of its method."""
    root = data_dir / PROFILES_DIR
    if info.method is ProductionMethod.UNIQUEIZATION:
        return load_uniq_profile(info.id, root)
    return load_profile(info.id, root)


def _counters(
    data_dir: Path,
    profiles: tuple[ProfileInfo, ...],
    global_config: GeneratorConfig,
) -> tuple[dict[str, int], dict[str, StepSettings], dict[str, StepState]]:
    """Synchronize the stock index and read stock, step settings and state.

    A database failure is logged and yields zeros with default settings:
    the list of profiles stays available even when accounting is broken.
    Each profile reads every step of its pipeline and joins their mode and
    trip state; the goal stays with the method step.
    """
    try:
        sync_stock(data_dir)
    except (OSError, DatabaseError) as ex:
        logger.bind(
            path=str(data_dir / DB_DIR / DB_FILENAME),
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось синхронизировать индекс стока")
        return {}, {}, {}
    db_path = data_dir / DB_DIR / DB_FILENAME
    try:
        connection = connect(db_path)
    except (OSError, DatabaseError) as ex:
        logger.bind(
            path=str(db_path),
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось прочитать настройки профилей")
        return {}, {}, {}
    try:
        stock = _ready_counts(connection, db_path, profiles)
        settings = _profile_settings(connection, profiles, global_config)
        states = {
            profile.id: aggregate_state(
                {step: get_state(connection, profile.id, step) for step in profile_steps(profile)}
            )
            for profile in profiles
        }
    except DatabaseError as ex:
        logger.bind(
            path=str(data_dir / DB_DIR / DB_FILENAME),
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось прочитать настройки профилей")
        return {}, {}, {}
    finally:
        connection.close()
    return stock, settings, states


def _profile_settings(
    connection: Connection,
    profiles: tuple[ProfileInfo, ...],
    global_config: GeneratorConfig,
) -> dict[str, StepSettings]:
    """Read every pipeline step of a profile and join them into one view.

    The mode of the profile is ``auto`` only when all applicable steps are
    automatic; the goal and thresholds stay with the method step.
    """
    settings: dict[str, StepSettings] = {}
    for profile in profiles:
        by_step = {
            step: read_step_settings(connection, profile.id, step, global_config)
            for step in profile_steps(profile)
        }
        settings[profile.id] = aggregate_settings(profile, by_step)
    return settings


def _ready_counts(
    connection: Connection,
    db_path: Path,
    profiles: tuple[ProfileInfo, ...],
) -> dict[str, int]:
    """Return ready stock of every profile by its own content type."""
    return {
        profile.id: count_ready(
            connection,
            db_path,
            profile.id,
            needs_title=(
                profile.profile_type is ProfileType.SHORTS
                and title_policy(profile.delivery.title).needs_generation
            ),
            content_type=content_type_of(profile.profile_type),
        )
        for profile in profiles
    }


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


__all__ = [
    "decide_refill",
    "get_profile",
    "get_profile_detail",
    "get_profile_view",
    "is_safe_profile_id",
    "list_profile_views",
    "list_profiles",
    "list_profiles_response",
    "preview_for_profile",
    "read_profile_prompts",
    "update_profile_settings",
    "write_card_prompt",
    "write_prompt_template",
    "write_text_prompt",
]
