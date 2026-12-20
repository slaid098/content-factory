"""Registry of generator profiles backed by the operational database.

The database holds the list of profiles and the theme and language of each
one; ``profile.yaml`` stays the storage of recipes, prompts and assets. The
directory of a profile is always derived from its id, so a GET never scans
``app_data/profiles``.

The registry deliberately does not call :func:`load_profile`: fonts, prompts
and appearance cards stay unvalidated until the generator needs them. The
``production`` block, however, is checked by the shared recipe validator, so a
broken producer, step type or QA check skips the profile here and the refill
never picks a recipe that ``generate_batch`` would reject.

Every writer of a profile indexes its YAML through :func:`index_profile`; the
API creation, the profile split and the one-shot YAML backfill share it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from loguru import logger

from content_factory.constants import (
    DB_DIR,
    DB_FILENAME,
    PROFILES_DIR,
    language_label,
)
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.profiles import (
    delete_registry_profile,
    deliverable_of,
    get_language,
    get_registry_profile,
    insert_language,
    insert_theme_if_missing,
    list_languages,
    list_profile_aliases,
    list_registry_profiles,
    resolve_registry_profile_id,
    upsert_registry_profile,
)
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.cubes.recipe import RecipeVariant
from content_factory.schemas.profiles.recipe import ProfileRecipe
from content_factory.schemas.profiles.registry import (
    ContentIdConfig,
    LanguageEntry,
    ProductionMethod,
    ProfileInfo,
    RegistryProfile,
    content_type_of,
    is_canonical_profile_id,
)
from content_factory.services import production
from content_factory.services.cubes.recipe import read_variants
from content_factory.utils.profiles import (
    read_profile_content_id,
    read_profile_delivery,
    read_profile_engine_profile,
    read_profile_identity,
    read_profile_language,
    read_profile_positive_int,
    read_profile_summary,
    read_profile_theme,
    read_profile_title,
    reject_uniq_generator_keys,
)

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

_PROFILE_FILENAME = "profile.yaml"
_SHARED_DIR = "_shared"


def list_profiles(data_dir: Path) -> tuple[ProfileInfo, ...]:
    """List registered profiles in id order.

    A profile whose ``profile.yaml`` is missing or malformed is skipped with a
    warning: the rest stay available and an empty registry yields an empty
    tuple. A database failure is logged and yields an empty tuple as well,
    because the catalog must not fail the whole request.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.

    Returns:
        Profiles sorted by ``id``.
    """
    try:
        rows, titles = _read_registry(data_dir)
    except (OSError, DatabaseError) as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось прочитать реестр профилей"
        )
        return ()
    profiles: list[ProfileInfo] = []
    for row in rows:
        try:
            profiles.append(_read_info(data_dir, row, titles.get(row.language, "")))
        except ProfileError as ex:
            logger.bind().warning("Профиль {} пропущен: {}", row.profile_id, ex)
    return tuple(profiles)


def resolve_profile_name(profiles: Sequence[ProfileInfo], name: str) -> ProfileInfo:
    """Return the one profile matching a canonical, full or short name.

    Exact matches by canonical public id or legacy full id take priority over
    short ``category/name`` suffix matches, so a canonical id is never
    shadowed by another category with the same short name. Ambiguity is
    checked separately inside the exact and inside the suffix candidates.

    Raises:
        ProfileError: No profile matches or the match is ambiguous.
    """
    exact = [profile for profile in profiles if profile.public_id == name or profile.id == name]
    candidates = exact or [profile for profile in profiles if profile.id.endswith(f"/{name}")]
    if not candidates:
        raise ProfileError(f"профиль не найден: {name}")
    if len(candidates) > 1:
        raise ProfileError(f"имя профиля неоднозначно, укажите категорию: {name}")
    return candidates[0]


def get_profile(data_dir: Path, profile_id: str) -> ProfileInfo:
    """Return one registered profile by ``<category>/<name>``.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Canonical ``profile_<N>``, legacy ``category/name`` or an
            alias of a registered profile.

    Returns:
        Registry fields of the profile.

    Raises:
        ProfileError: The id is unsafe, the profile is not registered, or its
            ``profile.yaml`` is missing or malformed.
    """
    if not is_safe_profile_id(profile_id):
        raise ProfileError(f"небезопасный id профиля: {profile_id!r}")
    row, title = _read_one(data_dir, profile_id)
    try:
        return _read_info(data_dir, row, title)
    except ProfileError as ex:
        raise ProfileError(f"профиль не найден: {profile_id}") from ex


def index_profile(
    data_dir: Path,
    profile_id: str,
    *,
    multi_channel: bool | None = None,
) -> ProfileInfo:
    """Index one ``profile.yaml`` into the database registry.

    This is the shared writer path: the API creation, the profile split and
    the YAML backfill all call it. Missing theme and language catalog rows are
    created with safe defaults so an existing YAML profile never loses its
    place; the API creation validates the catalogs before it writes anything.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.
        multi_channel: Explicit flag stored at creation; ``None`` keeps the
            value already stored for the profile and defaults a new row to
            ``False``.

    Returns:
        Registry fields of the indexed profile.

    Raises:
        ProfileError: The id is unsafe, the YAML is missing or malformed, the
            profile has no explicit theme, or its identity is invalid.
    """
    category, name = _split_id(profile_id)
    directory = data_dir / PROFILES_DIR / category / name
    data = _read_yaml(directory / _PROFILE_FILENAME)
    identity = read_profile_identity(data, profile_id)
    language = read_profile_language(data, profile_id)
    theme = read_profile_theme(data, profile_id)
    if identity.method is ProductionMethod.UNIQUEIZATION:
        reject_uniq_generator_keys(data, profile_id)
    stored_flag = _stored_multi_channel(data_dir, profile_id)
    row = RegistryProfile(
        profile_id=profile_id,
        name=name,
        language=language,
        theme=theme,
        profile_type=identity.profile_type,
        method=identity.method,
        pipeline=identity.pipeline,
        deliverable=deliverable_of(identity.method),
        multi_channel=stored_flag if multi_channel is None else multi_channel,
    )
    canonical = _write_registry(data_dir, row)
    return _read_info(data_dir, replace(row, canonical_id=canonical), language_label(language))


def is_safe_profile_id(profile_id: str) -> bool:
    """Return whether an id is a safe canonical or ``<category>/<name>`` id.

    Args:
        profile_id: Canonical ``profile_<N>`` or legacy ``dating/profile_2``.

    Returns:
        ``True`` for a canonical flat id or exactly two non-empty segments
        without path escapes.
    """
    return is_canonical_profile_id(profile_id) or _lexically_safe_parts(profile_id) is not None


def is_storage_profile_id(profile_id: str) -> bool:
    """Return whether an id has the lexical shape ``category/name``."""
    return _lexically_safe_parts(profile_id) is not None


def get_profile_aliases(data_dir: Path, profile_id: str) -> tuple[str, ...]:
    """Return every legacy alias of one registered profile."""
    if not is_safe_profile_id(profile_id):
        raise ProfileError(f"небезопасный id профиля: {profile_id!r}")
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        stored_id = resolve_registry_profile_id(connection, profile_id)
        if stored_id is None:
            raise ProfileError(f"профиль не найден: {profile_id}")
        return list_profile_aliases(connection, stored_id)
    finally:
        connection.close()


def remove_profile(data_dir: Path, profile_id: str) -> bool:
    """Remove one profile from the registry after its directory is archived.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.

    Returns:
        ``True`` when the row existed.

    Raises:
        ProfileError: The id is unsafe.
    """
    if not is_safe_profile_id(profile_id):
        raise ProfileError(f"небезопасный id профиля: {profile_id!r}")
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        removed = delete_registry_profile(connection, profile_id)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()
    return removed


def _read_registry(data_dir: Path) -> tuple[tuple[RegistryProfile, ...], dict[str, str]]:
    """Read every registry row and the language titles."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        return (
            list_registry_profiles(connection),
            {entry.code: entry.title for entry in list_languages(connection)},
        )
    finally:
        connection.close()


def _read_one(data_dir: Path, profile_id: str) -> tuple[RegistryProfile, str]:
    """Read one registry row by storage id, canonical id or alias."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        row = get_registry_profile(connection, profile_id)
        if row is None:
            raise ProfileError(f"профиль не найден: {profile_id}")
        if not row.canonical_id:
            fallback = profile_id if is_canonical_profile_id(profile_id) else ""
            row = replace(row, canonical_id=fallback)
        return row, _language_title(connection, row.language)
    finally:
        connection.close()


def _stored_multi_channel(data_dir: Path, profile_id: str) -> bool:
    """Return the stored multi-channel flag, or ``False`` for a new profile."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        row = get_registry_profile(connection, profile_id)
        return False if row is None else row.multi_channel
    finally:
        connection.close()


def _language_title(connection: Connection, code: str) -> str:
    """Return the stored language title, or the catalog fallback."""
    entry = get_language(connection, code)
    return entry.title if entry is not None else language_label(code)


def _write_registry(data_dir: Path, row: RegistryProfile) -> str:
    """Store one profile row and return its canonical id."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        insert_theme_if_missing(connection, row.theme, row.theme)
        insert_language(
            connection,
            LanguageEntry(
                code=row.language,
                title=language_label(row.language),
                stock_target=0,
            ),
        )
        canonical = upsert_registry_profile(connection, row)
        connection.commit()
        return canonical
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def _split_id(profile_id: str) -> tuple[str, str]:
    """Split a profile id and reject path escapes and absolute paths."""
    parts = _safe_parts(profile_id)
    if parts is None:
        raise ProfileError(f"небезопасный id профиля: {profile_id!r}")
    return parts


def _safe_parts(profile_id: str) -> tuple[str, str] | None:
    """Return the two id segments, or ``None`` for an unsafe id."""
    parts = _lexically_safe_parts(profile_id)
    if parts is None or parts[0] == _SHARED_DIR:
        return None
    return parts


def _lexically_safe_parts(profile_id: str) -> tuple[str, str] | None:
    """Return the two id segments without resolving reserved directories."""
    if Path(profile_id).is_absolute() or "\\" in profile_id:
        return None
    parts = profile_id.split("/")
    if len(parts) != 2 or any(part in {"", ".", ".."} for part in parts):
        return None
    return parts[0], parts[1]


def _read_info(data_dir: Path, row: RegistryProfile, language_title: str) -> ProfileInfo:
    """Build registry fields from a database row and its ``profile.yaml``.

    Raises:
        ProfileError: The directory or the YAML is missing or malformed, or
            the recipe is invalid.
    """
    category, name = _split_id(row.profile_id)
    directory = data_dir / PROFILES_DIR / category / name
    if (
        category == _SHARED_DIR
        or not directory.is_dir()
        or not (directory / _PROFILE_FILENAME).is_file()
    ):
        raise ProfileError(f"профиль не найден: {row.profile_id}")
    data = _read_yaml(directory / _PROFILE_FILENAME)
    uniq = row.method is ProductionMethod.UNIQUEIZATION
    if uniq:
        reject_uniq_generator_keys(data, row.profile_id)
    variants = read_variants(data, directory)
    recipe_only = bool(variants)
    if recipe_only:
        read_profile_identity(data, row.profile_id)
        outputs = _outputs_of_variants(variants)
    else:
        recipe = production.read_recipe(data, row.profile_id, directory=directory)
        outputs = _outputs_of_recipe(recipe)
    width = _optional_size(data, row.profile_id, uniq or recipe_only, "width")
    height = _optional_size(data, row.profile_id, uniq or recipe_only, "height")
    return ProfileInfo(
        id=row.profile_id,
        canonical_id=row.canonical_id,
        category=category,
        name=name,
        language=row.language,
        niche=row.theme,
        dir=directory,
        profile_type=row.profile_type,
        method=row.method,
        pipeline=row.pipeline,
        delivery=read_profile_delivery(data, row.profile_id),
        title=read_profile_title(data, row.profile_id),
        summary=read_profile_summary(data, row.profile_id),
        width=width,
        height=height,
        audio=(
            False
            if uniq
            else bool(
                data.get(
                    "audio",
                    row.method is ProductionMethod.GENERATION,
                )
            )
        ),
        engine_profile=read_profile_engine_profile(data, row.profile_id) if uniq else None,
        content_id=(read_profile_content_id(data, row.profile_id) if uniq else ContentIdConfig()),
        deliverable=row.deliverable,
        multi_channel=row.multi_channel,
        language_title=language_title,
        recipe_outputs=outputs,
    )


def _read_outputs(
    data: Mapping[str, Any],
    label: str,
    directory: Path | None = None,
) -> tuple[ContentType, ...]:
    """Return the deterministic content types of a validated profile recipe."""
    if directory is None:
        raise ProfileError(f"для проверки рецепта профиля {label} нужен каталог профиля")
    variants = read_variants(data, directory)
    if variants:
        return _outputs_of_variants(variants)
    recipe = production.read_recipe(data, label, directory=directory)
    return _outputs_of_recipe(recipe)


def _outputs_of_variants(
    variants: Sequence[RecipeVariant],
) -> tuple[ContentType, ...]:
    """Return the union of variant types in canonical order."""
    present = {variant.type for variant in variants}
    return tuple(item for item in (ContentType.VIDEO, ContentType.PHOTO) if item in present)


def _outputs_of_recipe(recipe: ProfileRecipe) -> tuple[ContentType, ...]:
    """Return the content types of a legacy validated production recipe."""
    if not recipe.layers:
        present = {content_type_of(recipe.profile_type)}
    else:
        present = {ContentType(layer.output.value) for layer in recipe.layers}
    return tuple(item for item in (ContentType.VIDEO, ContentType.PHOTO) if item in present)


def _optional_size(
    data: Mapping[str, Any],
    profile_id: str,
    optional: bool,
    key: str,
) -> int | None:
    """Read an optional size for recipe-only profiles and keep legacy required."""
    if optional:
        if key not in data or data[key] is None:
            return None
        return read_profile_positive_int(data, key, profile_id)
    return read_profile_positive_int(data, key, profile_id)


def _read_yaml(path: Path) -> Mapping[str, Any]:
    """Read ``profile.yaml`` as a mapping."""
    try:
        payload: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as ex:
        raise ProfileError(f"не удалось прочитать {path}: файл не в UTF-8") from ex
    except OSError as ex:
        raise ProfileError(f"не удалось прочитать {path}: {ex}") from ex
    except yaml.YAMLError as ex:
        raise ProfileError(f"не удалось разобрать {path}: {ex}") from ex
    if not isinstance(payload, dict):
        raise ProfileError(f"profile.yaml должен быть словарём: {path}")
    return payload


__all__ = [
    "ProfileInfo",
    "get_profile",
    "get_profile_aliases",
    "index_profile",
    "is_safe_profile_id",
    "is_storage_profile_id",
    "list_profiles",
    "remove_profile",
]
