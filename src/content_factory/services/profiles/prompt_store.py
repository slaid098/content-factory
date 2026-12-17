"""Database adapter of profile text prompts, checks, topics and settings.

The API service stays free of database imports: this adapter owns the
connection lifecycle and maps row records to the service read model.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.profile_text import (
    get_prompt,
    get_text_settings,
    list_checks,
    list_prompts,
    list_topics,
    upsert_prompt,
)
from content_factory.exceptions.errors import ProfileStorageError

if TYPE_CHECKING:
    from content_factory.db.profile_text_records import (
        CheckRecord,
        PromptRecord,
        TextSettings,
        TopicRecord,
    )
    from content_factory.schemas.database.port import Connection

_PromptRows = tuple[
    tuple["PromptRecord", ...],
    tuple["CheckRecord", ...],
    tuple["TopicRecord", ...],
    "TextSettings",
]


def load_prompt_rows(
    data_dir: Path,
    profile_id: str,
    *,
    connection: Connection | None = None,
) -> _PromptRows:
    """Read text cards, checks, topics and settings of one profile."""
    owned = connection is None
    db = connection
    try:
        if db is None:
            db = connect(data_dir / DB_DIR / DB_FILENAME)
        return (
            tuple(list_prompts(db, profile_id, role="text", enabled_only=True)),
            tuple(list_checks(db, profile_id, enabled_only=False)),
            tuple(list_topics(db, profile_id, active_only=False)),
            get_text_settings(db, profile_id),
        )
    finally:
        if owned and db is not None:
            db.close()


def store_text_prompt(
    data_dir: Path,
    profile_id: str,
    text: str,
    *,
    connection: Connection | None = None,
) -> str:
    """Store the ``main`` text card and return its identifier."""
    owned = connection is None
    db = connection
    try:
        if db is None:
            db = connect(data_dir / DB_DIR / DB_FILENAME)
        record = _save_text_card(db, profile_id, text)
    except (OSError, DatabaseError) as ex:
        raise ProfileStorageError(f"не удалось сохранить текст профиля: {ex}") from ex
    finally:
        if owned and db is not None:
            db.close()
    return record.card_id


def _save_text_card(db: Connection, profile_id: str, text: str) -> PromptRecord:
    """Upsert the primary card while preserving its presentation fields."""
    existing = get_prompt(db, profile_id, "text", "main")
    if existing is None:
        return upsert_prompt(
            db,
            profile_id,
            "text",
            "main",
            text,
            position=0,
            enabled=True,
        )
    return upsert_prompt(
        db,
        profile_id,
        "text",
        "main",
        text,
        title=existing.title,
        description=existing.description,
        position=existing.position,
        enabled=existing.enabled,
    )


def load_profile_checks(data_dir: Path, profile_id: str) -> tuple[object, ...]:
    """Read every stored declarative check, tolerating a broken database."""
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError):
        return ()
    try:
        return tuple(list_checks(connection, profile_id, enabled_only=False))
    except DatabaseError:
        return ()
    finally:
        connection.close()


__all__ = [
    "load_profile_checks",
    "load_prompt_rows",
    "store_text_prompt",
]
