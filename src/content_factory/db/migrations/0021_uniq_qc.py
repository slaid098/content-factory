"""Independent QC gate of the uniq copies.

``uniq_qc`` is keyed by the same logical copy as ``uniq_claims`` and records
the CF-side check that must pass before a rendered copy may leave the uniq
pipeline. The engine result stays in ``uniq_claims.result_json``; this table
keeps only the link hashes, the lease of the checking worker and its verdict.
A lease makes the check resumable after a crash, and an expired running row is
claimed again by the next tick.

The migration is portable between SQLite and PostgreSQL and safe to apply on a
database that already has the table.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0021"

_UNIQ_QC = """
CREATE TABLE IF NOT EXISTS uniq_qc (
    profile_id TEXT NOT NULL,
    source_path TEXT NOT NULL,
    copy_index INTEGER NOT NULL,
    status TEXT NOT NULL,
    owner TEXT NOT NULL DEFAULT '',
    lease_until TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0,
    result_sha256 TEXT,
    output_sha256 TEXT,
    reason TEXT,
    checked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, source_path, copy_index)
)
"""

_QUEUE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_uniq_qc_queue
ON uniq_qc(status, lease_until)
"""


def apply(connection: Connection) -> None:
    """Create the uniq QC table and its queue index.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_UNIQ_QC)
    connection.execute(_QUEUE_INDEX)


__all__ = ["VERSION", "apply"]
