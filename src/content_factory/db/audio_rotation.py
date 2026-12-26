"""Circular music rotation cursor of a profile overlay.

The overlay plays one track per clip and rotates through the profile track
list. The cursor lives in the operational database, keyed by profile and
rotation key, so the order survives a restart and several workers never take
the same position: the cursor move and the per-item claim are written in one
transaction. A retried item keeps the track it already took.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from content_factory.schemas.database.port import Connection

DEFAULT_KEY = "music"


@dataclass(frozen=True, slots=True)
class TrackClaim:
    """Track index already given to one item of a rotation."""

    track_index: int
    created_at: str


def _iso(now: datetime) -> str:
    """Return an ISO timestamp string for *now*."""
    return now.isoformat()


def _from_row(row: Any) -> TrackClaim:
    """Build a TrackClaim from a database row."""
    return TrackClaim(track_index=int(row[0]), created_at=str(row[1]))


def get_cursor(connection: Connection, *, profile_id: str, rotation_key: str) -> int:
    """Return the stored rotation cursor, or ``0`` for a fresh rotation."""
    row = connection.execute(
        """
        SELECT cursor_index FROM profile_audio_rotation
        WHERE profile_id = ? AND rotation_key = ?
        """,
        (profile_id, rotation_key),
    ).fetchone()
    return 0 if row is None else int(row[0])


def set_cursor(
    connection: Connection,
    *,
    profile_id: str,
    rotation_key: str,
    cursor: int,
    now: datetime,
) -> int:
    """Store the rotation cursor and return it."""
    connection.execute(
        """
        INSERT INTO profile_audio_rotation (profile_id, rotation_key, cursor_index, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(profile_id, rotation_key) DO UPDATE SET
            cursor_index = excluded.cursor_index,
            updated_at = excluded.updated_at
        """,
        (profile_id, rotation_key, int(cursor), _iso(now)),
    )
    return int(cursor)


def get_item_claim(
    connection: Connection,
    *,
    profile_id: str,
    rotation_key: str,
    item_key: str,
) -> TrackClaim | None:
    """Return the track already given to one item, if any."""
    row = connection.execute(
        """
        SELECT track_index, created_at FROM profile_audio_rotation_claims
        WHERE profile_id = ? AND rotation_key = ? AND item_key = ?
        """,
        (profile_id, rotation_key, item_key),
    ).fetchone()
    return None if row is None else _from_row(row)


def _lock_cursor(
    connection: Connection,
    *,
    profile_id: str,
    rotation_key: str,
    now: datetime,
) -> int:
    """Create and lock the cursor row of one rotation for the claim."""
    connection.execute(
        """
        INSERT INTO profile_audio_rotation (profile_id, rotation_key, cursor_index, updated_at)
        VALUES (?, ?, 0, ?)
        ON CONFLICT(profile_id, rotation_key) DO NOTHING
        """,
        (profile_id, rotation_key, _iso(now)),
    )
    suffix = " FOR UPDATE" if connection.dialect == "postgres" else ""
    row = connection.execute(
        f"""
        SELECT cursor_index FROM profile_audio_rotation
        WHERE profile_id = ? AND rotation_key = ?{suffix}
        """,
        (profile_id, rotation_key),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"rotation {profile_id}/{rotation_key} cursor is missing after insert")
    return int(row[0])


def claim_track(
    connection: Connection,
    *,
    profile_id: str,
    rotation_key: str,
    track_count: int,
    item_key: str,
    now: datetime,
) -> int:
    """Atomically take the next track index of the circular rotation.

    Returns the track already claimed by ``(profile_id, rotation_key,
    item_key)`` when the item was served before, otherwise advances the
    cursor, stores the claim and returns the new index. The caller owns the
    transaction started here and commits or rolls it back.

    Raises:
        ValueError: ``track_count`` is not a positive integer.
    """
    if isinstance(track_count, bool) or not isinstance(track_count, int) or track_count <= 0:
        raise ValueError("track_count должен быть целым числом > 0")
    connection.begin()
    try:
        existing = get_item_claim(
            connection,
            profile_id=profile_id,
            rotation_key=rotation_key,
            item_key=item_key,
        )
        if existing is not None:
            connection.commit()
            return existing.track_index
        cursor = _lock_cursor(connection, profile_id=profile_id, rotation_key=rotation_key, now=now)
        index = cursor % track_count
        set_cursor(
            connection,
            profile_id=profile_id,
            rotation_key=rotation_key,
            cursor=cursor + 1,
            now=now,
        )
        connection.execute(
            """
            INSERT INTO profile_audio_rotation_claims (
                profile_id, rotation_key, item_key, track_index, created_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (profile_id, rotation_key, item_key, index, _iso(now)),
        )
        connection.commit()
        return index
    except BaseException:
        connection.rollback()
        raise


class AudioRotationStore:
    """Connection-bound adapter of the profile music rotation."""

    __slots__ = ("_connection",)

    def __init__(self, connection: Connection) -> None:
        """Bind the adapter to an open connection of the operational database."""
        self._connection = connection

    @property
    def connection(self) -> Connection:
        """Return the connection the adapter writes through."""
        return self._connection

    def get_cursor(self, *, profile_id: str, rotation_key: str) -> int:
        """Return the stored rotation cursor, or ``0`` for a fresh rotation."""
        return get_cursor(self._connection, profile_id=profile_id, rotation_key=rotation_key)

    def set_cursor(
        self,
        *,
        profile_id: str,
        rotation_key: str,
        cursor: int,
        now: datetime,
    ) -> int:
        """Store the rotation cursor and return it."""
        return set_cursor(
            self._connection,
            profile_id=profile_id,
            rotation_key=rotation_key,
            cursor=cursor,
            now=now,
        )

    def get_item_claim(
        self,
        *,
        profile_id: str,
        rotation_key: str,
        item_key: str,
    ) -> TrackClaim | None:
        """Return the track already given to one item, if any."""
        return get_item_claim(
            self._connection,
            profile_id=profile_id,
            rotation_key=rotation_key,
            item_key=item_key,
        )

    def claim(
        self,
        *,
        profile_id: str,
        rotation_key: str,
        track_count: int,
        item_key: str,
        now: datetime,
    ) -> int:
        """Atomically take the next track index of the circular rotation."""
        return claim_track(
            self._connection,
            profile_id=profile_id,
            rotation_key=rotation_key,
            track_count=track_count,
            item_key=item_key,
            now=now,
        )


__all__ = [
    "DEFAULT_KEY",
    "AudioRotationStore",
    "TrackClaim",
    "claim_track",
    "get_cursor",
    "get_item_claim",
    "set_cursor",
]
