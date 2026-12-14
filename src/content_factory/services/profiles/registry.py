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

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from loguru import logger

from content_factory.constants import (
    DB_DIR,
    DB_FILENAME,
    NICHE_CODE_RE,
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
    list_registry_profiles,
    upsert_registry_profile,
)
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.registry import (
    LanguageEntry,
    ProductionMethod,
    ProfileInfo,
    RegistryProfile,
)
from content_factory.services import production
from content_factory.utils.profiles import (
    read_profile_delivery,
    read_profile_engine_profile,
    read_profile_identity,
    read_profile_language,
    read_profile_positive_int,
    read_profile_summary,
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


def get_profile(data_dir: Path, profile_id: str) -> ProfileInfo:
    """Return one registered profile by ``<category>/<name>``.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.

    Returns:
        Registry fields of the profile.

    Raises:
        ProfileError: The id is unsafe, the profile is not registered, or its
            ``profile.yaml`` is missing or malformed.
    """
    _split_id(profile_id)
    row, title = _read_one(data_dir, profile_id)
    try:
        return _read_info(data_dir, row, title)
    except ProfileError as ex:
        raise ProfileError(f"профиль не найден: {profile_id}") from ex


def index_profile(data_dir: Path, profile_id: str) -> ProfileInfo:
    """Index one ``profile.yaml`` into the database registry.

    This is the shared writer path: the API creation, the profile split and
    the YAML backfill all call it. Missing theme and language catalog rows are
    created with safe defaults so an existing YAML profile never loses its
    place; the API creation validates the catalogs before it writes anything.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_2``.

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
    theme = _read_theme(data, profile_id)
    if identity.method is ProductionMethod.UNIQUEIZATION:
        reject_uniq_generator_keys(data, profile_id)
    row = RegistryProfile(
        profile_id=profile_id,
        name=name,
        language=language,
        theme=theme,
        profile_type=identity.profile_type,
        method=identity.method,
        pipeline=identity.pipeline,
        deliverable=deliverable_of(identity.method),
    )
    _write_registry(data_dir, row)
    return _read_info(data_dir, row, language_label(language))


def is_safe_profile_id(profile_id: str) -> bool:
    """Return whether an id is a safe ``<category>/<name>`` pair.

    Args:
        profile_id: Profile identifier such as ``dating/profile_2``.

    Returns:
        ``True`` for exactly two non-empty segments without path escapes.
    """
    return _lexically_safe_parts(profile_id) is not None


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
    _split_id(profile_id)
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
    """Read one registry row and its language title."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        row = get_registry_profile(connection, profile_id)
        if row is None:
            raise ProfileError(f"профиль не найден: {profile_id}")
        return row, _language_title(connection, row.language)
    finally:
        connection.close()


def _language_title(connection: Connection, code: str) -> str:
    """Return the stored language title, or the catalog fallback."""
    entry = get_language(connection, code)
    return entry.title if entry is not None else language_label(code)


def _write_registry(data_dir: Path, row: RegistryProfile) -> None:
    """Store one profile row together with its theme and language references."""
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
        upsert_registry_profile(connection, row)
        connection.commit()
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
    production.read_recipe(data, row.profile_id)
    return ProfileInfo(
        id=row.profile_id,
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
        width=None if uniq else read_profile_positive_int(data, "width", row.profile_id),
        height=None if uniq else read_profile_positive_int(data, "height", row.profile_id),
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
        deliverable=row.deliverable,
        language_title=language_title,
    )


def _read_theme(data: Mapping[str, Any], label: str) -> str:
    """Return the explicit theme of a profile.

    ``theme`` wins over the legacy ``niche`` key. The category or the
    directory of the profile is never used as a fallback.

    Raises:
        ProfileError: Both keys are missing, blank or malformed.
    """
    raw = data.get("theme")
    if raw is None:
        raw = data.get("niche")
    if not isinstance(raw, str) or not raw.strip():
        raise ProfileError(f"в профиле {label} нет явной темы: укажите theme или niche")
    value = raw.strip()
    if NICHE_CODE_RE.fullmatch(value) is None:
        raise ProfileError(f"в профиле {label} недопустимая тема: {value!r}")
    return value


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
    "index_profile",
    "is_safe_profile_id",
    "list_profiles",
    "remove_profile",
]
