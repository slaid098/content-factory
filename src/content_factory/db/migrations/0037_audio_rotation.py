"""Circular music rotation state of a profile overlay.

``profile_audio_rotation`` holds the rotation cursor per profile and rotation
key; ``profile_audio_rotation_claims`` remembers which track index an item
already took, so a retried item keeps its track instead of advancing the
cursor again. There are no foreign keys: the state is portable between SQLite
and PostgreSQL and the statements are safe to apply twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0037"

_CURSORS = """
CREATE TABLE IF NOT EXISTS profile_audio_rotation (
    profile_id TEXT NOT NULL,
    rotation_key TEXT NOT NULL,
    cursor_index INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, rotation_key)
)
"""

_CLAIMS = """
CREATE TABLE IF NOT EXISTS profile_audio_rotation_claims (
    profile_id TEXT NOT NULL,
    rotation_key TEXT NOT NULL,
    item_key TEXT NOT NULL,
    track_index INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, rotation_key, item_key)
)
"""


def apply(connection: Connection) -> None:
    """Create the audio rotation cursor and item claims tables.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_CLAIMS)
    connection.execute(_CURSORS)


__all__ = ["VERSION", "apply"]
