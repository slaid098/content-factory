"""Registry of profiles and the theme and language catalogs they reference.

The file system stays the storage of ``profile.yaml``, prompts, recipes and
assets, but it is no longer the source of profile metadata. Three tables hold
the list of profiles and the two catalogs:

* ``themes`` — the user-facing theme of a profile, an explicit value that is
  never derived from the profile id or its directory;
* ``languages`` — every language added to the system with its General stock
  target; the presence of a row means the language is enabled;
* ``profiles`` — one row per profile with its identity and a ``deliverable``
  flag: a uniqueization profile produces service content for other profiles
  and is not offered as a delivery profile.

Deleting a theme or a language that a profile still uses fails on the foreign
key instead of cascading into the profile list. The migration is portable
between SQLite and PostgreSQL and safe to apply twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0026"

_THEMES = """
CREATE TABLE IF NOT EXISTS themes (
    code TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_LANGUAGES = """
CREATE TABLE IF NOT EXISTS languages (
    code TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    stock_target INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_PROFILES = """
CREATE TABLE IF NOT EXISTS profiles (
    profile_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    language TEXT NOT NULL,
    theme TEXT NOT NULL,
    profile_type TEXT NOT NULL,
    method TEXT NOT NULL,
    pipeline TEXT NOT NULL,
    deliverable INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (language) REFERENCES languages(code) ON DELETE RESTRICT,
    FOREIGN KEY (theme) REFERENCES themes(code) ON DELETE RESTRICT
)
"""

_INDEXES = (
    """
    CREATE INDEX IF NOT EXISTS idx_profiles_deliverable_theme
    ON profiles(deliverable, theme)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_profiles_deliverable_language
    ON profiles(deliverable, language)
    """,
)


def apply(connection: Connection) -> None:
    """Create the profile registry and both catalogs.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_THEMES)
    connection.execute(_LANGUAGES)
    connection.execute(_PROFILES)
    for statement in _INDEXES:
        connection.execute(statement)


__all__ = ["VERSION", "apply"]
