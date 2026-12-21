"""Read-side queries of the generic production item queue and journal.

Rows and journal entries are returned newest first with an explicit limit;
filters are optional and combine by AND. Statements use the shared ``?``
port, so SQLite and PostgreSQL execute the same SQL.
"""

from __future__ import annotations

from collections.abc import Sequence

from content_factory.db.item_store import (
    _ITEM_COLUMNS,
    _JOURNAL_COLUMNS,
    JournalEntry,
    ProductionItem,
    _item_from_row,
    _journal_from_row,
)
from content_factory.schemas.database.port import Connection


def list_items(
    connection: Connection,
    profile_id: str,
    *,
    variant_id: str | None = None,
    step_id: str | None = None,
    status: str | Sequence[str] | None = None,
    limit: int = 50,
) -> list[ProductionItem]:
    """Read queue rows of one profile, newest first, with a limit.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier.
        variant_id: Optional variant filter.
        step_id: Optional step filter.
        status: Optional status or statuses filter.
        limit: Maximum number of rows; a non-positive limit selects nothing.

    Returns:
        Rows ordered by ``created_at`` descending and their identity.
    """
    if limit <= 0:
        return []
    conditions = ["profile_id = ?"]
    params: list[object] = [profile_id]
    if variant_id is not None:
        conditions.append("variant_id = ?")
        params.append(variant_id)
    if step_id is not None:
        conditions.append("step_id = ?")
        params.append(step_id)
    if status is not None:
        if isinstance(status, str):
            conditions.append("status = ?")
            params.append(status)
        else:
            statuses = tuple(status)
            if not statuses:
                return []
            placeholders = ", ".join("?" for _ in statuses)
            conditions.append(f"status IN ({placeholders})")
            params.extend(statuses)
    params.append(limit)
    rows = connection.execute(
        f"""
        SELECT {_ITEM_COLUMNS} FROM production_items
        WHERE {" AND ".join(conditions)}
        ORDER BY created_at DESC, variant_id, item_key, step_id
        LIMIT ?
        """,
        tuple(params),
    ).fetchall()
    return [_item_from_row(row) for row in rows]


def list_journal(
    connection: Connection,
    profile_id: str,
    *,
    variant_id: str | None = None,
    item_key: str | None = None,
    step_id: str | None = None,
    limit: int = 100,
) -> list[JournalEntry]:
    """Read journal events of one profile, newest first, with a limit.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier.
        variant_id: Optional variant filter.
        item_key: Optional item filter.
        step_id: Optional step filter.
        limit: Maximum number of events; a non-positive limit selects nothing.

    Returns:
        Journal entries ordered by ``created_at`` and event id descending.
    """
    if limit <= 0:
        return []
    conditions = ["profile_id = ?"]
    params: list[object] = [profile_id]
    if variant_id is not None:
        conditions.append("variant_id = ?")
        params.append(variant_id)
    if item_key is not None:
        conditions.append("item_key = ?")
        params.append(item_key)
    if step_id is not None:
        conditions.append("step_id = ?")
        params.append(step_id)
    params.append(limit)
    rows = connection.execute(
        f"""
        SELECT {_JOURNAL_COLUMNS} FROM production_item_journal
        WHERE {" AND ".join(conditions)}
        ORDER BY created_at DESC, event_id DESC
        LIMIT ?
        """,
        tuple(params),
    ).fetchall()
    return [_journal_from_row(row) for row in rows]


__all__ = ["list_items", "list_journal"]
