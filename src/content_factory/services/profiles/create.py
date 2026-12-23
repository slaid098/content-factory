"""Atomic creation of a recipe-only profile from the API contract.

The client describes the profile identity and its ``recipe.variants``; every
production detail lives inside a cube step. The server therefore never derives
a legacy ``production`` recipe from the declared type and method, and a
request can never inject a producer, a generator asset, the external uniq
engine identity or Content ID thresholds.

The profile is assembled in a staging directory under the profiles root. Only a
fully loaded profile is moved to its final place with :func:`os.replace`; any
error removes the staging directory and leaves no half-written profile behind.
"""

from __future__ import annotations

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
    ProductionMethod,
    ProfileInfo,
)
from content_factory.services.catalog import validate_values
from content_factory.services.generator import load_profile
from content_factory.services.profiles.registry import (
    get_profile,
    index_profile,
    is_storage_profile_id,
)
from content_factory.utils.profiles import (
    read_profile_checks,
    read_profile_delivery,
    read_profile_identity,
    read_profile_summary,
    read_profile_title,
    reject_legacy_profile_keys,
)
from content_factory.utils.prompts import write_text_file

_SHARED_DIR = "_shared"
_RESERVED_CATEGORIES = frozenset({_SHARED_DIR, "supplier"})
_STAGING_PREFIX = ".staging-"
_PROFILE_FILENAME = "profile.yaml"


def create_profile(data_dir: Path, request: ProfileCreateRequest) -> ProfileInfo:
    """Create a recipe-only profile atomically from a validated API request.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        request: Creation body with the identity and the recipe of the profile.

    Returns:
        Registry fields of the created profile.

    Raises:
        ProfileExistsError: A directory with the requested id already exists.
        ProfileValidationError: The id is unsafe or reserved, the type and
            method pair is unsupported, the request creates a legacy or
            uniqueization profile, or the assembled recipe does not load
            through the standard loaders.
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
    _validate_document(data, profile_id)
    staging_root = _staging_root(profiles_root)
    try:
        staging_profile = staging_root / category / name
        _make_staging_profile(staging_profile)
        _write_profile(staging_profile, data)
        staged_name = staging_profile.relative_to(profiles_root).as_posix()
        _load_staged(data, staged_name, profiles_root, staging_profile, profile_id)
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
    """Build the ``profile.yaml`` mapping of a recipe-only profile.

    Raises:
        ProfileValidationError: The identity, the type and method pair or the
            delivery policy do not belong to a recipe profile, or the request
            asks for the retired uniqueization creation path.
    """
    data: dict[str, Any] = {
        "profile_type": request.profile_type.value,
        "method": request.method.value,
        "pipeline": [block.value for block in request.pipeline],
        "language": request.language,
        "niche": request.theme,
        "recipe": {"variants": dict(request.recipe.variants)},
    }
    try:
        identity = read_profile_identity(data, profile_id)
    except ProfileError as ex:
        raise ProfileValidationError(str(ex)) from ex
    if identity.method is ProductionMethod.UNIQUEIZATION:
        raise ProfileValidationError(
            f"создание профиля {profile_id}: method=uniqueization не поддерживается"
        )
    if request.title is not None:
        data["title"] = request.title
    if request.summary is not None:
        data["summary"] = request.summary
    if request.delivery is not None:
        data["delivery"] = _delivery_data(request.delivery)
    if request.checks is not None:
        data["checks"] = [dict(check) for check in request.checks]
    return data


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


def _validate_document(data: Mapping[str, Any], profile_id: str) -> None:
    """Validate the in-memory profile before any file is written.

    Raises:
        ProfileValidationError: The identity, a legacy key or the delivery
            block is malformed.
    """
    try:
        read_profile_identity(data, profile_id)
        reject_legacy_profile_keys(data, profile_id)
        read_profile_delivery(data, profile_id)
        read_profile_title(data, profile_id)
        read_profile_summary(data, profile_id)
        read_profile_checks(data, profile_id)
    except ProfileError as ex:
        raise ProfileValidationError(str(ex)) from ex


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


def _write_profile(directory: Path, data: Mapping[str, Any]) -> None:
    """Write ``profile.yaml`` of the staged profile.

    Raises:
        ProfileStorageError: The file cannot be written.
    """
    write_text_file(
        directory / _PROFILE_FILENAME,
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
    )


def _load_staged(
    data: Mapping[str, Any],
    staged_name: str,
    profiles_root: Path,
    staging_profile: Path,
    profile_id: str,
) -> None:
    """Load the staged profile through the recipe branch of the loader.

    Raises:
        ProfileValidationError: The staged profile does not load, has no
            ``recipe.variants``, declares a legacy-only key or points a check
            to a missing prompt file.
    """
    try:
        loaded = load_profile(staged_name, profiles_root)
        if not loaded.recipe_variants:
            raise ProfileError(f"профиль {profile_id} должен содержать recipe.variants")
        read_profile_checks(data, profile_id, directory=staging_profile)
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
