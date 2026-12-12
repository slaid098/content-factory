"""Claims and a separate cursor of the independent uniq producer.

``uniq_claims`` records one logical copy of a profile source: its copy index,
attempt, lease owner and the paths of the attempt, published output and result.
The primary key makes two concurrent producers unable to claim the same logical
copy. ``uniq_cursors`` is a namespace of its own, so the legacy
:class:`~content_factory.services.uniqueizer.queue.UniqueizerQueue` and the new
producer never compete for ``source_cursors``.

The migration is portable between SQLite and PostgreSQL and safe to apply on a
database that already has the tables.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0017"

_UNIQ_CURSORS = """
CREATE TABLE IF NOT EXISTS uniq_cursors (
    language TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    last_path TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (language, profile_id)
)
"""

_UNIQ_CLAIMS = """
CREATE TABLE IF NOT EXISTS uniq_claims (
    language TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    source_path TEXT NOT NULL,
    copy_index INTEGER NOT NULL,
    source_sha256 TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    item TEXT NOT NULL,
    run_id TEXT NOT NULL,
    attempt_dir TEXT,
    previous_attempt_dir TEXT,
    published_path TEXT,
    published_result_path TEXT,
    output_sha256 TEXT,
    result_json TEXT,
    error TEXT,
    owner TEXT NOT NULL,
    lease_until TEXT NOT NULL,
    journaled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, source_path, copy_index)
)
"""

_CLAIM_INDEX = """
CREATE INDEX IF NOT EXISTS idx_uniq_claims_queue
ON uniq_claims(profile_id, status, lease_until)
"""

_ITEM_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_uniq_claims_run_item
ON uniq_claims(profile_id, run_id, item)
"""


def apply(connection: Connection) -> None:
    """Create the uniq claim table and its isolated cursor namespace.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_UNIQ_CURSORS)
    connection.execute(_UNIQ_CLAIMS)
    connection.execute(_CLAIM_INDEX)
    connection.execute(_ITEM_INDEX)


__all__ = ["VERSION", "apply"]
