"""Read-only views of the production item queue and its journal."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect_readonly
from content_factory.db.item_queries import list_items, list_journal
from content_factory.schemas.steps.api import (
    ITEMS_DEFAULT_LIMIT,
    JOURNAL_DEFAULT_LIMIT,
    ProductionItemsResponse,
    ProductionItemView,
    ProductionJournalEntryView,
    ProductionJournalResponse,
)
from content_factory.services.profiles import get_profile

if TYPE_CHECKING:
    from content_factory.db.item_store import JournalEntry, ProductionItem

_DROP = object()
_DENIED_OUTPUT_TOKENS = frozenset(
    {
        "prompt",
        "prompts",
        "text",
        "content",
        "contents",
        "media",
        "image",
        "images",
        "video",
        "videos",
        "audio",
        "base64",
        "blob",
        "binary",
        "data",
        "raw",
        "response",
        "answer",
        "completion",
        "message",
        "rules",
        "instruction",
        "instructions",
        "template",
        "rubric",
        "question",
        "questions",
        "criteria",
        "document",
        "body",
    }
)
_SAFE_OUTPUT_STRING_KEYS = frozenset(
    {"path", "kind", "model", "name", "id", "key", "file", "filename", "codec", "format"}
)
_SAFE_OUTPUT_LIST_KEYS = frozenset({"tags", "labels", "names"})


def _is_safe_output_key(key: str) -> bool:
    """Return whether an output key cannot carry prompt or media content."""
    normalized = re.sub(r"[^a-z0-9]+", "_", key.strip().lower()).strip("_")
    if not normalized:
        return False
    return set(normalized.split("_")).isdisjoint(_DENIED_OUTPUT_TOKENS)


def _safe_output_value(key: str, value: Any) -> Any:
    """Project one nested output value, dropping content-bearing strings."""
    if isinstance(value, Mapping):
        projected: dict[str, Any] = {}
        for raw_key, item in value.items():
            name = str(raw_key)
            if not _is_safe_output_key(name):
                continue
            safe = _safe_output_value(name, item)
            if safe is not _DROP:
                projected[name] = safe
        return projected
    if isinstance(value, list | tuple):
        items: list[Any] = []
        for item in value:
            safe = _safe_output_value(key, item)
            if safe is not _DROP:
                items.append(safe)
        return items
    if isinstance(value, str):
        return value if key in _SAFE_OUTPUT_STRING_KEYS or key in _SAFE_OUTPUT_LIST_KEYS else _DROP
    if value is None or isinstance(value, bool | int | float):
        return value
    return _DROP


def _safe_outputs(outputs: Mapping[str, Any]) -> dict[str, Any]:
    """Return outputs without prompt bodies, media content or input echoes."""
    projected = _safe_output_value("", outputs)
    return projected if isinstance(projected, dict) else {}


def _item_view(row: ProductionItem) -> ProductionItemView:
    """Project one queue row into its read-only API view."""
    return ProductionItemView(
        profile_id=row.profile_id,
        variant_id=row.variant_id,
        item_key=row.item_key,
        step_id=row.step_id,
        status=row.status,
        outputs=_safe_outputs(row.outputs),
        reason=row.reason,
        error=row.error,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _journal_view(row: JournalEntry) -> ProductionJournalEntryView:
    """Project one journal entry into its read-only API view."""
    return ProductionJournalEntryView(
        event_id=row.event_id,
        profile_id=row.profile_id,
        variant_id=row.variant_id,
        item_key=row.item_key,
        step_id=row.step_id,
        event=row.event,
        reason=row.reason,
        created_at=row.created_at,
    )


def list_profile_items(
    data_dir: Path,
    profile_id: str,
    *,
    limit: int = ITEMS_DEFAULT_LIMIT,
) -> ProductionItemsResponse:
    """Read the newest queue rows of one profile without writing anything.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_1``.
        limit: Maximum number of rows; validated by the route.

    Returns:
        Newest-first rows with their statuses, reasons and outputs.

    Raises:
        ProfileError: The id is unsafe, the profile is missing or malformed.
        DatabaseError: The database cannot be opened or queried.
        OSError: The database file or its directory cannot be accessed.
    """
    info = get_profile(data_dir, profile_id)
    connection = connect_readonly(data_dir / DB_DIR / DB_FILENAME)
    try:
        rows = list_items(connection, info.id, limit=limit)
    finally:
        connection.close()
    return ProductionItemsResponse(
        profile_id=info.public_id,
        items=tuple(_item_view(row) for row in rows),
    )


def list_profile_journal(
    data_dir: Path,
    profile_id: str,
    *,
    limit: int = JOURNAL_DEFAULT_LIMIT,
) -> ProductionJournalResponse:
    """Read the newest journal events of one profile without writing anything.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_1``.
        limit: Maximum number of events; validated by the route.

    Returns:
        Newest-first journal events with their step, event, reason and time.

    Raises:
        ProfileError: The id is unsafe, the profile is missing or malformed.
        DatabaseError: The database cannot be opened or queried.
        OSError: The database file or its directory cannot be accessed.
    """
    info = get_profile(data_dir, profile_id)
    connection = connect_readonly(data_dir / DB_DIR / DB_FILENAME)
    try:
        rows = list_journal(connection, info.id, limit=limit)
    finally:
        connection.close()
    return ProductionJournalResponse(
        profile_id=info.public_id,
        entries=tuple(_journal_view(row) for row in rows),
    )


__all__ = [
    "list_profile_items",
    "list_profile_journal",
]
