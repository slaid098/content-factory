"""Generic queue of production items, their step rows and append-only journal.

One row of ``production_items`` is one step of one item of one variant of one
profile. The primary key repeats the full identity, so an enqueue or an
advanced step never creates a duplicate row. ``production_item_journal``
keeps every transition as a separate append-only row: a non-ok event stores
its reason, JSON columns are plain text and all times are ISO 8601 strings.
The statements are portable between SQLite and PostgreSQL and safe to apply
twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0034"

_PRODUCTION_ITEMS = """
CREATE TABLE IF NOT EXISTS production_items (
    profile_id TEXT NOT NULL,
    variant_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    step_id TEXT NOT NULL,
    status TEXT NOT NULL,
    inputs TEXT NOT NULL,
    outputs TEXT NOT NULL,
    state TEXT NOT NULL,
    reason TEXT,
    error TEXT,
    lease_owner TEXT,
    lease_until TEXT,
    leased_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, variant_id, item_key, step_id)
)
"""

_PRODUCTION_ITEM_JOURNAL = """
CREATE TABLE IF NOT EXISTS production_item_journal (
    event_id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL,
    variant_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    step_id TEXT NOT NULL,
    event TEXT NOT NULL,
    reason TEXT,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""

_ITEMS_QUEUE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_production_items_queue
ON production_items (profile_id, variant_id, step_id, status, created_at, item_key)
"""

_ITEMS_PROFILE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_production_items_profile_created
ON production_items (profile_id, created_at DESC, variant_id, item_key, step_id)
"""

_JOURNAL_PROFILE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_production_item_journal_profile_created
ON production_item_journal (profile_id, created_at DESC, event_id DESC)
"""

_JOURNAL_ITEM_INDEX = """
CREATE INDEX IF NOT EXISTS idx_production_item_journal_item
ON production_item_journal (profile_id, variant_id, item_key, step_id, created_at)
"""


def apply(connection: Connection) -> None:
    """Create the production item queue and its journal with their indexes.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_PRODUCTION_ITEMS)
    connection.execute(_PRODUCTION_ITEM_JOURNAL)
    connection.execute(_ITEMS_QUEUE_INDEX)
    connection.execute(_ITEMS_PROFILE_INDEX)
    connection.execute(_JOURNAL_PROFILE_INDEX)
    connection.execute(_JOURNAL_ITEM_INDEX)


__all__ = ["VERSION", "apply"]
