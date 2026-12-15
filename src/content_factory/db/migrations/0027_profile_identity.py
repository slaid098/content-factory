"""Canonical flat profile ids and legacy aliases.

The registry key stays the storage key of the profile directory
(``category/name``); every profile now also has a canonical flat
``profile_<N>`` id and any legacy id resolves through ``profile_aliases``.
Existing rows keep their data: canonical ids are allocated deterministically
in sorted legacy-id order, preferring the profile name when it is already a
free ``profile_<N>`` id. The migration is portable between SQLite and
PostgreSQL and safe to apply twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from content_factory.schemas.profiles.registry import allocate_canonical_id

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0027"

_ADD_CANONICAL = "ALTER TABLE profiles ADD COLUMN canonical_id TEXT"
_ALIASES = """
CREATE TABLE IF NOT EXISTS profile_aliases (
    alias TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE
)
"""
_INDEXES = (
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_profiles_canonical_id
    ON profiles(canonical_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_profile_aliases_profile_id
    ON profile_aliases(profile_id)
    """,
)


def apply(connection: Connection) -> None:
    """Add canonical ids, the alias table and deterministic legacy aliases.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    if not connection.has_table("profiles"):
        return
    if "canonical_id" not in connection.columns("profiles"):
        connection.execute(_ADD_CANONICAL)
    connection.execute(_ALIASES)
    _backfill(connection)
    for statement in _INDEXES:
        connection.execute(statement)


def _backfill(connection: Connection) -> None:
    """Assign canonical ids and alias rows to every existing profile."""
    rows = connection.execute(
        "SELECT profile_id, name, canonical_id FROM profiles ORDER BY profile_id"
    ).fetchall()
    used = {
        str(row["canonical_id"])
        for row in rows
        if row["canonical_id"] is not None and str(row["canonical_id"]).strip()
    }
    for row in rows:
        profile_id = str(row["profile_id"])
        canonical = row["canonical_id"]
        if canonical is None or not str(canonical).strip():
            canonical = allocate_canonical_id(used, str(row["name"]))
            connection.execute(
                "UPDATE profiles SET canonical_id = ? WHERE profile_id = ?",
                (canonical, profile_id),
            )
            used.add(str(canonical))
        connection.execute(
            "INSERT INTO profile_aliases (alias, profile_id) VALUES (?, ?) "
            "ON CONFLICT(alias) DO NOTHING",
            (profile_id, profile_id),
        )


__all__ = ["VERSION", "apply"]
