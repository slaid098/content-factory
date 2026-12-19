"""Database registry of profiles and the theme and language catalogs.

The registry is the single source of profile metadata; ``profile.yaml`` stays
the storage of recipes, prompts and assets. Every writer of a profile goes
through :func:`upsert_registry_profile`, so a new profile cannot exist on disk
without a registry row.

A profile is service content when its method is ``uniqueization``: it produces
copies for other profiles and is not offered as a delivery profile. The flag
is derived from the method and never from the profile name or its directory.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from content_factory.db.connection import Connection
from content_factory.schemas.profiles.registry import (
    LanguageEntry,
    PipelineBlock,
    ProductionMethod,
    ProfileType,
    RegistryProfile,
    ThemeEntry,
    allocate_canonical_id,
)

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Row

_SELECT_THEMES = "SELECT code, title FROM themes ORDER BY title, code"
_SELECT_THEME = "SELECT code, title FROM themes WHERE code = ?"
_INSERT_THEME = """
INSERT INTO themes (code, title, created_at, updated_at)
VALUES (?, ?, ?, ?)
ON CONFLICT(code) DO NOTHING
"""
_UPDATE_THEME = "UPDATE themes SET title = ?, updated_at = ? WHERE code = ?"
_DELETE_THEME = "DELETE FROM themes WHERE code = ?"

_SELECT_LANGUAGES = "SELECT code, title, stock_target FROM languages ORDER BY title, code"
_SELECT_LANGUAGE = "SELECT code, title, stock_target FROM languages WHERE code = ?"
_INSERT_LANGUAGE = """
INSERT INTO languages (code, title, stock_target, created_at, updated_at)
VALUES (?, ?, ?, ?, ?)
ON CONFLICT(code) DO NOTHING
"""
_UPDATE_LANGUAGE = "UPDATE languages SET stock_target = ?, updated_at = ? WHERE code = ?"
_DELETE_LANGUAGE = "DELETE FROM languages WHERE code = ?"

_PROFILE_COLUMNS = (
    "profile_id, name, language, theme, profile_type, method, pipeline, deliverable, "
    "canonical_id, multi_channel"
)
_SELECT_PROFILES = f"""
SELECT {_PROFILE_COLUMNS}
FROM profiles
ORDER BY profile_id
"""
_SELECT_PROFILE = f"""
SELECT {_PROFILE_COLUMNS}
FROM profiles
WHERE profile_id = ?
"""
_SELECT_PROFILE_BY_CANONICAL = f"""
SELECT {_PROFILE_COLUMNS}
FROM profiles
WHERE canonical_id = ?
"""
_SELECT_PROFILE_BY_ALIAS = """
SELECT p.profile_id, p.name, p.language, p.theme, p.profile_type, p.method,
       p.pipeline, p.deliverable, p.canonical_id, p.multi_channel
FROM profiles p
JOIN profile_aliases a ON a.profile_id = p.profile_id
WHERE a.alias = ?
"""
_SELECT_CANONICAL_IDS = """
SELECT canonical_id FROM profiles
WHERE canonical_id IS NOT NULL AND canonical_id <> ''
"""
_INSERT_ALIAS = """
INSERT INTO profile_aliases (alias, profile_id)
VALUES (?, ?)
ON CONFLICT(alias) DO NOTHING
"""
_SELECT_ALIASES = """
SELECT alias FROM profile_aliases
WHERE profile_id = ?
ORDER BY alias
"""
_DELETE_ALIASES = "DELETE FROM profile_aliases WHERE profile_id = ?"
_UPSERT_PROFILE = """
INSERT INTO profiles (
    profile_id, name, language, theme, profile_type, method, pipeline,
    deliverable, canonical_id, multi_channel, created_at, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(profile_id) DO UPDATE SET
    name = excluded.name,
    language = excluded.language,
    theme = excluded.theme,
    profile_type = excluded.profile_type,
    method = excluded.method,
    pipeline = excluded.pipeline,
    deliverable = excluded.deliverable,
    canonical_id = excluded.canonical_id,
    multi_channel = excluded.multi_channel,
    updated_at = excluded.updated_at
"""
_DELETE_PROFILE = "DELETE FROM profiles WHERE profile_id = ?"
_COUNT_PROFILES = "SELECT COUNT(*) AS total FROM profiles"
_COUNT_BY_THEME = "SELECT COUNT(*) AS total FROM profiles WHERE theme = ?"
_COUNT_BY_LANGUAGE = "SELECT COUNT(*) AS total FROM profiles WHERE language = ?"


def deliverable_of(method: ProductionMethod) -> bool:
    """Return whether a profile of *method* is a delivery profile.

    Uniqueization produces copies for other profiles, so its own output is
    service content and never appears in user-facing filters.
    """
    return method is not ProductionMethod.UNIQUEIZATION


def list_themes(connection: Connection) -> tuple[ThemeEntry, ...]:
    """Return every theme of the catalog, sorted by title."""
    rows = connection.execute(_SELECT_THEMES).fetchall()
    return tuple(ThemeEntry(code=str(row["code"]), title=str(row["title"])) for row in rows)


def get_theme(connection: Connection, code: str) -> ThemeEntry | None:
    """Return one theme of the catalog, or ``None`` when it is absent."""
    row = connection.execute(_SELECT_THEME, (code,)).fetchone()
    return None if row is None else ThemeEntry(str(row["code"]), str(row["title"]))


def insert_theme_if_missing(connection: Connection, code: str, title: str) -> bool:
    """Add a theme unless it exists; return whether a row was inserted."""
    now = _now()
    cursor = connection.execute(_INSERT_THEME, (code, title, now, now))
    return cursor.rowcount > 0


def upsert_theme(connection: Connection, code: str, title: str) -> None:
    """Insert a theme or update its title."""
    now = _now()
    if insert_theme_if_missing(connection, code, title):
        return
    connection.execute(_UPDATE_THEME, (title, now, code))


def delete_theme(connection: Connection, code: str) -> bool:
    """Delete an unused theme; a used one fails on the foreign key.

    Returns:
        ``True`` when a row was deleted.
    """
    return connection.execute(_DELETE_THEME, (code,)).rowcount > 0


def list_languages(connection: Connection) -> tuple[LanguageEntry, ...]:
    """Return every language added to the system, sorted by title."""
    rows = connection.execute(_SELECT_LANGUAGES).fetchall()
    return tuple(
        LanguageEntry(
            code=str(row["code"]),
            title=str(row["title"]),
            stock_target=int(row["stock_target"]),
        )
        for row in rows
    )


def get_language(connection: Connection, code: str) -> LanguageEntry | None:
    """Return one language of the catalog, or ``None`` when it is absent."""
    row = connection.execute(_SELECT_LANGUAGE, (code,)).fetchone()
    if row is None:
        return None
    return LanguageEntry(
        code=str(row["code"]),
        title=str(row["title"]),
        stock_target=int(row["stock_target"]),
    )


def insert_language(connection: Connection, entry: LanguageEntry) -> bool:
    """Add a language unless it exists; return whether a row was inserted."""
    now = _now()
    cursor = connection.execute(
        _INSERT_LANGUAGE,
        (entry.code, entry.title, entry.stock_target, now, now),
    )
    return cursor.rowcount > 0


def update_language_target(connection: Connection, code: str, stock_target: int) -> bool:
    """Set the General stock target of a language; return whether it exists."""
    return connection.execute(_UPDATE_LANGUAGE, (stock_target, _now(), code)).rowcount > 0


def delete_language(connection: Connection, code: str) -> bool:
    """Delete an unused language; a used one fails on the foreign key.

    Returns:
        ``True`` when a row was deleted.
    """
    return connection.execute(_DELETE_LANGUAGE, (code,)).rowcount > 0


def list_registry_profiles(
    connection: Connection,
    *,
    deliverable: bool | None = None,
) -> tuple[RegistryProfile, ...]:
    """Return registry profiles in id order, optionally of one delivery kind."""
    rows = connection.execute(_SELECT_PROFILES).fetchall()
    profiles = tuple(_registry_profile(row) for row in rows)
    if deliverable is None:
        return profiles
    return tuple(profile for profile in profiles if profile.deliverable is deliverable)


def get_registry_profile(connection: Connection, profile_id: str) -> RegistryProfile | None:
    """Return one registry profile by storage id, canonical id or alias."""
    row = connection.execute(_SELECT_PROFILE, (profile_id,)).fetchone()
    if row is None:
        row = connection.execute(_SELECT_PROFILE_BY_CANONICAL, (profile_id,)).fetchone()
    if row is None:
        row = connection.execute(_SELECT_PROFILE_BY_ALIAS, (profile_id,)).fetchone()
    return None if row is None else _registry_profile(row)


def resolve_registry_profile_id(connection: Connection, profile_id: str) -> str | None:
    """Return the storage profile id of a storage id, canonical id or alias."""
    row = get_registry_profile(connection, profile_id)
    return None if row is None else row.profile_id


def list_profile_aliases(connection: Connection, profile_id: str) -> tuple[str, ...]:
    """Return every legacy alias of one stored profile id."""
    rows = connection.execute(_SELECT_ALIASES, (profile_id,)).fetchall()
    return tuple(str(row["alias"]) for row in rows)


def upsert_registry_profile(connection: Connection, profile: RegistryProfile) -> str:
    """Insert or refresh one profile row and return its canonical id.

    A new row keeps the canonical id passed by the caller, otherwise reuses
    the stored canonical id, otherwise gets the smallest free ``profile_<N>``.
    The storage id is always recorded as a legacy alias.
    """
    existing = _direct_profile(connection, profile.profile_id)
    requested = profile.canonical_id.strip()
    if requested:
        canonical = requested
    elif existing is not None and existing.canonical_id:
        canonical = existing.canonical_id
    else:
        used = {
            str(row["canonical_id"]) for row in connection.execute(_SELECT_CANONICAL_IDS).fetchall()
        }
        canonical = allocate_canonical_id(used, profile.name)
    now = _now()
    connection.execute(
        _UPSERT_PROFILE,
        (
            profile.profile_id,
            profile.name,
            profile.language,
            profile.theme,
            profile.profile_type.value,
            profile.method.value,
            _pipeline_text(profile.pipeline),
            int(deliverable_of(profile.method)),
            canonical,
            int(profile.multi_channel),
            now,
            now,
        ),
    )
    connection.execute(_INSERT_ALIAS, (profile.profile_id, profile.profile_id))
    return canonical


def delete_registry_profile(connection: Connection, profile_id: str) -> bool:
    """Delete one profile row and its aliases; return whether it existed."""
    stored_id = resolve_registry_profile_id(connection, profile_id) or profile_id
    connection.execute(_DELETE_ALIASES, (stored_id,))
    return connection.execute(_DELETE_PROFILE, (stored_id,)).rowcount > 0


def _direct_profile(connection: Connection, profile_id: str) -> RegistryProfile | None:
    """Return one registry profile by its stored profile id only."""
    row = connection.execute(_SELECT_PROFILE, (profile_id,)).fetchone()
    return None if row is None else _registry_profile(row)


def count_registry_profiles(connection: Connection) -> int:
    """Return the number of registered profiles."""
    row = connection.execute(_COUNT_PROFILES).fetchone()
    return 0 if row is None else int(row["total"])


def count_profiles_by_theme(connection: Connection, code: str) -> int:
    """Return how many profiles reference a theme."""
    row = connection.execute(_COUNT_BY_THEME, (code,)).fetchone()
    return 0 if row is None else int(row["total"])


def count_profiles_by_language(connection: Connection, code: str) -> int:
    """Return how many profiles reference a language."""
    row = connection.execute(_COUNT_BY_LANGUAGE, (code,)).fetchone()
    return 0 if row is None else int(row["total"])


def _registry_profile(row: Row) -> RegistryProfile:
    """Build one registry profile from a database row."""
    return RegistryProfile(
        profile_id=str(row["profile_id"]),
        name=str(row["name"]),
        language=str(row["language"]),
        theme=str(row["theme"]),
        profile_type=ProfileType(str(row["profile_type"])),
        method=ProductionMethod(str(row["method"])),
        pipeline=_parse_pipeline(str(row["pipeline"])),
        deliverable=bool(row["deliverable"]),
        canonical_id=str(row["canonical_id"] or ""),
        multi_channel=bool(row["multi_channel"]),
    )


def _pipeline_text(pipeline: tuple[PipelineBlock, ...]) -> str:
    """Serialize a pipeline in the JSON form the registry stores."""
    return json.dumps([block.value for block in pipeline])


def _parse_pipeline(text: str) -> tuple[PipelineBlock, ...]:
    """Parse the stored pipeline back into ordered blocks."""
    return tuple(PipelineBlock(value) for value in json.loads(text))


def _now() -> str:
    """Return the current UTC moment as an ISO 8601 string."""
    return datetime.now(UTC).isoformat()


__all__ = [
    "count_profiles_by_language",
    "count_profiles_by_theme",
    "count_registry_profiles",
    "delete_language",
    "delete_registry_profile",
    "delete_theme",
    "deliverable_of",
    "get_language",
    "get_registry_profile",
    "get_theme",
    "insert_language",
    "insert_theme_if_missing",
    "list_languages",
    "list_profile_aliases",
    "list_registry_profiles",
    "list_themes",
    "resolve_registry_profile_id",
    "update_language_target",
    "upsert_registry_profile",
    "upsert_theme",
]
