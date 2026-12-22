"""Atomic creation of a profile from the API contract.

The client describes the profile and its text assets; the server derives the
``production`` recipe from the declared type and method, so a request can never
inject a producer, an effect, a seed or another recipe key of the external uniq
engine.

The profile is assembled in a staging directory under the profiles root. Only a
fully loaded profile is moved to its final place with :func:`os.replace`; any
error removes the staging directory and leaves no half-written profile behind.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from content_factory.constants import PROFILES_DIR
from content_factory.exceptions.errors import (
    CatalogValidationError,
    DatabaseError,
    ProfileExistsError,
    ProfileStorageError,
    ProfileValidationError,
)
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.api import ProfileCreateDelivery, ProfileCreateRequest
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileInfo,
    ProfileType,
)
from content_factory.services import production
from content_factory.services.catalog import validate_values
from content_factory.services.generator import (
    load_profile,
    load_uniq_profile,
    validate_background,
)
from content_factory.services.profiles.registry import (
    get_profile,
    index_profile,
    is_storage_profile_id,
)
from content_factory.utils.profiles import (
    read_profile_content_id,
    read_profile_delivery,
    read_profile_identity,
    read_profile_summary,
    read_profile_title,
)
from content_factory.utils.prompts import (
    validate_prompt_text,
    write_look_overrides,
    write_text_file,
)

_SHARED_DIR = "_shared"
_RESERVED_CATEGORIES = frozenset({_SHARED_DIR, "supplier"})
_STAGING_PREFIX = ".staging-"
_PROFILE_FILENAME = "profile.yaml"
_LOOKS_FILENAME = "looks.yaml"
_PROMPT_TEMPLATE_FILENAME = "prompt_template.txt"
_TEXT_PROMPT_FILENAME = "text_prompt.txt"
_NEGATIVE_PROMPT_FILENAME = "negative_prompt.txt"
_WORKFLOW_FILENAME = "workflow.json"

_RECIPES: Mapping[tuple[ProfileType, ProductionMethod], tuple[str, str, tuple[str, ...]]] = {
    (ProfileType.SHORTS, ProductionMethod.GENERATION): (
        production.VAST_PRODUCER,
        "video",
        ("clef", "mp4"),
    ),
    (ProfileType.SHORTS, ProductionMethod.PROGRAMMATIC): (
        production.SCRIPT_PRODUCER,
        "video",
        ("mp4",),
    ),
    (ProfileType.POSTS, ProductionMethod.PROGRAMMATIC): (
        production.CARD_PRODUCER,
        "photo",
        ("image",),
    ),
}
"""The server-owned recipe of every supported type and method pair."""

_UNIQ_FORBIDDEN = (
    "count",
    "width",
    "height",
    "frames",
    "frames_jitter",
    "fps",
    "image",
    "gpu",
    "max_cost",
    "audio",
    "looks",
    "look_overrides",
    "workflow",
    "prompt_template",
    "negative_prompt",
)
"""Generator fields that a uniqueization profile never accepts."""

_SCALAR_FIELDS = (
    "title",
    "summary",
    "count",
    "width",
    "height",
    "frames",
    "frames_jitter",
    "fps",
    "image",
    "gpu",
    "max_cost",
)


def create_profile(data_dir: Path, request: ProfileCreateRequest) -> ProfileInfo:
    """Create a profile atomically from a validated API request.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        request: Creation body with the identity and text assets of the profile.

    Returns:
        Registry fields of the created profile.

    Raises:
        ProfileExistsError: A directory with the requested id already exists.
        ProfileValidationError: The id is unsafe or reserved, the type and
            method pair is unsupported, a required asset is missing, or the
            assembled profile does not load through the standard loaders.
        ProfileStorageError: The staging directory or a profile file cannot be
            written, or the final directory cannot be created.
    """
    profile_id = request.target_id
    category, name = _safe_parts(profile_id)
    profiles_root = data_dir / PROFILES_DIR
    final_dir = profiles_root / category / name
    if final_dir.exists():
        raise ProfileExistsError(f"профиль уже существует: {profile_id}")
    _require_catalog(data_dir, request)

    data = _profile_data(request, profile_id)
    _validate_font_names(request, profile_id)
    _validate_prompts(request)
    _validate_document(data, profile_id)
    staging_root = _staging_root(profiles_root)
    try:
        staging_profile = staging_root / category / name
        _make_staging_profile(staging_profile)
        _write_assets(staging_profile, request, data)
        staged_name = staging_profile.relative_to(profiles_root).as_posix()
        _load_staged(request, staged_name, profiles_root, staging_profile, profile_id)
        if final_dir.exists():
            raise ProfileExistsError(f"профиль уже существует: {profile_id}")
        try:
            final_dir.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging_profile, final_dir)  # noqa: PTH105 - контракт: os.replace
        except OSError as ex:
            if final_dir.exists():
                raise ProfileExistsError(f"профиль уже существует: {profile_id}") from ex
            raise ProfileStorageError(f"не удалось создать профиль {profile_id}: {ex}") from ex
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)

    logger.bind(profile_id=profile_id).info("Создан профиль {}", profile_id)
    try:
        index_profile(data_dir, profile_id, multi_channel=request.multi_channel)
    except (OSError, DatabaseError, ProfileError) as ex:
        shutil.rmtree(final_dir, ignore_errors=True)
        raise ProfileStorageError(
            f"не удалось записать профиль {profile_id} в реестр: {ex}"
        ) from ex
    try:
        return get_profile(data_dir, profile_id)
    except ProfileError as ex:
        raise ProfileStorageError(f"созданный профиль не читается: {profile_id}") from ex


def _require_catalog(data_dir: Path, request: ProfileCreateRequest) -> None:
    """Reject a theme or a language that is not in the catalogs.

    Raises:
        ProfileValidationError: The theme or the language is not added.
        ProfileStorageError: The catalogs cannot be read.
    """
    try:
        validate_values(data_dir, theme=request.theme, language=request.language)
    except CatalogValidationError as ex:
        raise ProfileValidationError(str(ex)) from ex
    except (OSError, DatabaseError) as ex:
        raise ProfileStorageError(f"не удалось проверить справочники профиля: {ex}") from ex


def _profile_data(request: ProfileCreateRequest, profile_id: str) -> dict[str, Any]:
    """Build the ``profile.yaml`` mapping and validate its contract.

    Raises:
        ProfileValidationError: The identity, the method fields or the
            delivery policy do not belong to the declared profile.
    """
    data: dict[str, Any] = {
        "profile_type": request.profile_type.value,
        "method": request.method.value,
        "pipeline": [block.value for block in request.pipeline],
        "language": request.language,
        "niche": request.theme,
    }
    try:
        identity = read_profile_identity(data, profile_id)
    except ProfileError as ex:
        raise ProfileValidationError(str(ex)) from ex
    if identity.method is ProductionMethod.UNIQUEIZATION:
        _check_uniq(request, identity.pipeline, profile_id)
        if request.engine_profile is not None:
            data["engine_profile"] = request.engine_profile
        if request.content_id is not None:
            content_id: dict[str, Any] = {}
            if request.content_id.max_similarity is not None:
                content_id["max_similarity"] = request.content_id.max_similarity
            if request.content_id.max_copy_similarity is not None:
                content_id["max_copy_similarity"] = request.content_id.max_copy_similarity
            if content_id:
                data["content_id"] = content_id
    else:
        if request.engine_profile is not None:
            raise ProfileValidationError(
                f"в профиле {profile_id} engine_profile допустим только для uniqueization"
            )
        if request.content_id is not None:
            raise ProfileValidationError(
                f"в профиле {profile_id} content_id допустим только для uniqueization"
            )
        producer, content_type, checks = _RECIPES[(identity.profile_type, identity.method)]
        data["production"] = [{"producer": producer, "type": content_type, "qa": list(checks)}]
        data["audio"] = request.audio if request.audio is not None else False
    if request.checks is not None:
        data["checks"] = [dict(check) for check in request.checks]
    for field in _SCALAR_FIELDS:
        value = getattr(request, field)
        if value is not None:
            data[field] = value
    for field in ("font", "footer_font"):
        value = getattr(request, field)
        if value is not None:
            data[field] = value
    if request.look_overrides is not None and request.looks is None:
        raise ProfileValidationError(f"в профиле {profile_id} look_overrides требует looks")
    if request.delivery is not None:
        data["delivery"] = _delivery_data(request.delivery)
    return data


def _check_uniq(
    request: ProfileCreateRequest,
    pipeline: tuple[PipelineBlock, ...],
    profile_id: str,
) -> None:
    """Reject generator assets and require the engine identity of a uniq profile.

    Raises:
        ProfileValidationError: The request names a generator field, misses
            ``engine_profile``, or sends text assets without a text block.
    """
    found = [name for name in _UNIQ_FORBIDDEN if _provided(request, name)]
    if found:
        raise ProfileValidationError(
            f"в uniq-профиле {profile_id} запрещены поля: {', '.join(found)}"
        )
    if request.engine_profile is None:
        raise ProfileValidationError(f"в профиле {profile_id} обязателен engine_profile")
    if PipelineBlock.TEXT not in pipeline:
        text_fields = [
            name for name in ("font", "footer_font", "text_prompt") if _provided(request, name)
        ]
        if text_fields:
            raise ProfileValidationError(
                f"в uniq-профиле {profile_id} без text-блока запрещены поля: "
                f"{', '.join(text_fields)}"
            )


def _provided(request: ProfileCreateRequest, name: str) -> bool:
    """Return whether the client sent *name*, including an explicit ``false``."""
    if name == "audio":
        return name in request.model_fields_set
    return getattr(request, name) is not None


def _delivery_data(delivery: ProfileCreateDelivery) -> dict[str, Any]:
    """Build the ``delivery`` block, omitting absent title fields."""
    data: dict[str, Any] = {}
    if delivery.title is not None:
        title: dict[str, Any] = {"mode": delivery.title.mode.value}
        for field in ("value", "model", "rules"):
            value = getattr(delivery.title, field)
            if value is not None:
                title[field] = value
        data["title"] = title
    if delivery.hashtags is not None:
        data["hashtags"] = list(delivery.hashtags)
    return data


def _validate_document(
    data: Mapping[str, Any],
    profile_id: str,
    directory: Path | None = None,
) -> None:
    """Validate the in-memory profile before any file is written.

    Raises:
        ProfileValidationError: The recipe, the identity or the delivery block
            is malformed.
    """
    try:
        read_profile_identity(data, profile_id)
        production.read_recipe(data, profile_id, directory=directory)
        read_profile_content_id(data, profile_id)
        read_profile_delivery(data, profile_id)
        read_profile_title(data, profile_id)
        read_profile_summary(data, profile_id)
    except ProfileError as ex:
        raise ProfileValidationError(str(ex)) from ex


def _validate_prompts(request: ProfileCreateRequest) -> None:
    """Reject blank prompts and prompts over the shared length limit.

    Raises:
        ProfileValidationError: A prompt is blank or too long.
    """
    for name, value in (
        ("prompt_template", request.prompt_template),
        ("text_prompt", request.text_prompt),
        ("negative_prompt", request.negative_prompt),
    ):
        if value is None:
            continue
        try:
            validate_prompt_text(value)
        except ProfileValidationError as ex:
            raise ProfileValidationError(f"{name}: {ex}") from ex


def _validate_font_names(request: ProfileCreateRequest, profile_id: str) -> None:
    """Reject a font name that could escape the profile or shared fonts folder.

    The file itself is resolved by the standard loader, which checks the
    profile ``fonts`` folder and then ``profiles/_shared/fonts``.

    Raises:
        ProfileValidationError: A font value contains a path separator or a
            parent-directory segment.
    """
    for field in ("font", "footer_font"):
        name = getattr(request, field)
        if name is None:
            continue
        if "/" in name or "\\" in name or ".." in name:
            raise ProfileValidationError(
                f"в профиле {profile_id} {field} должен быть именем файла, а не путём: {name!r}"
            )


def _staging_root(profiles_root: Path) -> Path:
    """Create a private staging directory inside the profiles root.

    The shared ``_shared`` folder stays visible to the loaders because the
    staging directory is a sibling of it, not a copy of the profile tree.

    Raises:
        ProfileStorageError: The directory cannot be created.
    """
    try:
        profiles_root.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix=_STAGING_PREFIX, dir=profiles_root))
    except OSError as ex:
        raise ProfileStorageError(f"не удалось создать staging-каталог профиля: {ex}") from ex


def _make_staging_profile(staging_profile: Path) -> None:
    """Create the category and name directories of the staged profile."""
    try:
        staging_profile.mkdir(parents=True)
    except OSError as ex:
        raise ProfileStorageError(f"не удалось создать staging-каталог профиля: {ex}") from ex


def _write_assets(
    directory: Path,
    request: ProfileCreateRequest,
    data: Mapping[str, Any],
) -> None:
    """Write ``profile.yaml`` and every text asset of the request.

    Raises:
        ProfileStorageError: A file cannot be written.
    """
    write_text_file(
        directory / _PROFILE_FILENAME,
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
    )
    if request.looks is not None:
        write_text_file(
            directory / _LOOKS_FILENAME,
            yaml.safe_dump(
                {"looks": [dict(card) for card in request.looks]},
                allow_unicode=True,
                sort_keys=False,
            ),
        )
    if request.look_overrides is not None:
        write_look_overrides(directory, request.look_overrides)
    if request.prompt_template is not None:
        write_text_file(directory / _PROMPT_TEMPLATE_FILENAME, request.prompt_template)
    if request.text_prompt is not None:
        write_text_file(directory / _TEXT_PROMPT_FILENAME, request.text_prompt)
    if request.negative_prompt is not None:
        write_text_file(directory / _NEGATIVE_PROMPT_FILENAME, request.negative_prompt)
    if request.workflow is not None:
        write_text_file(
            directory / _WORKFLOW_FILENAME,
            json.dumps(request.workflow, ensure_ascii=False, indent=2) + "\n",
        )


def _load_staged(
    request: ProfileCreateRequest,
    staged_name: str,
    profiles_root: Path,
    staging_profile: Path,
    profile_id: str,
) -> None:
    """Load the staged profile with the standard method loader.

    Raises:
        ProfileValidationError: The staged profile does not load or a script
            background is invalid.
    """
    try:
        if request.method is ProductionMethod.UNIQUEIZATION:
            load_uniq_profile(staged_name, profiles_root)
        else:
            loaded = load_profile(staged_name, profiles_root)
            if production.SCRIPT_PRODUCER in {layer.producer for layer in loaded.production}:
                for look in loaded.looks:
                    validate_background(look)
    except ProfileError as ex:
        raise ProfileValidationError(
            _clean_message(ex, staged_name, staging_profile, profiles_root, profile_id)
        ) from ex


def _clean_message(
    ex: ProfileError,
    staged_name: str,
    staging_profile: Path,
    profiles_root: Path,
    profile_id: str,
) -> str:
    """Hide the staging and data paths from a validation message."""
    message = str(ex).replace(str(staging_profile), profile_id).replace(staged_name, profile_id)
    return message.replace(str(profiles_root), PROFILES_DIR)


def _safe_parts(profile_id: str) -> tuple[str, str]:
    """Split a profile id and reject unsafe or reserved segments.

    Raises:
        ProfileValidationError: The id escapes the profiles root or names the
            shared asset directory.
    """
    if not is_storage_profile_id(profile_id):
        raise ProfileValidationError(f"небезопасный id профиля: {profile_id!r}")
    category, name = profile_id.split("/", 1)
    if category in _RESERVED_CATEGORIES or name == _SHARED_DIR:
        raise ProfileValidationError(f"id профиля зарезервирован: {profile_id!r}")
    return category, name


__all__ = ["create_profile"]
