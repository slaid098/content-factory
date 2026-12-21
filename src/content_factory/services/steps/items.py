"""Read-only views of the production item queue and its journal."""

from __future__ import annotations

from pathlib import Path

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect_readonly
from content_factory.db.item_queries import list_items, list_journal
from content_factory.db.item_store import JournalEntry, ProductionItem
from content_factory.schemas.steps.api import (
    ProductionItemsResponse,
    ProductionItemView,
    ProductionJournalEntryView,
    ProductionJournalResponse,
)
from content_factory.services.profiles import get_profile

ITEMS_DEFAULT_LIMIT = 50
ITEMS_MAX_LIMIT = 200
JOURNAL_DEFAULT_LIMIT = 100
JOURNAL_MAX_LIMIT = 500


def _item_view(row: ProductionItem) -> ProductionItemView:
    """Project one queue row into its read-only API view."""
    return ProductionItemView(
        profile_id=row.profile_id,
        variant_id=row.variant_id,
        item_key=row.item_key,
        step_id=row.step_id,
        status=row.status,
        inputs=dict(row.inputs),
        outputs=dict(row.outputs),
        state=dict(row.state),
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
        data=dict(row.data),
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
    "ITEMS_DEFAULT_LIMIT",
    "ITEMS_MAX_LIMIT",
    "JOURNAL_DEFAULT_LIMIT",
    "JOURNAL_MAX_LIMIT",
    "list_profile_items",
    "list_profile_journal",
]
