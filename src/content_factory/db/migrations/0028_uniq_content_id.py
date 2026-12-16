"""Content ID verdict, similarity values and compact attempt records of uniq.

The uniq QC row keeps the Content ID status and reason next to the two
similarity measurements. A compact ``uniq_attempts`` table records the outcome
of every quality attempt so retention can remove terminal rows older than the
TTL without touching an active copy. The migration is idempotent and portable
between SQLite and PostgreSQL.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0028"

_COLUMNS = (
    ("content_id_status", "ALTER TABLE uniq_qc ADD COLUMN content_id_status TEXT"),
    ("content_id_reason", "ALTER TABLE uniq_qc ADD COLUMN content_id_reason TEXT"),
    ("similarity_original", "ALTER TABLE uniq_qc ADD COLUMN similarity_original REAL"),
    (
        "similarity_max_sibling",
        "ALTER TABLE uniq_qc ADD COLUMN similarity_max_sibling REAL",
    ),
)

_ATTEMPTS = """
CREATE TABLE IF NOT EXISTS uniq_attempts (
    profile_id TEXT NOT NULL,
    source_path TEXT NOT NULL,
    copy_index INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    similarity_original REAL,
    similarity_max_sibling REAL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, source_path, copy_index, attempt)
)
"""

_INDEXES = (
    """
    CREATE INDEX IF NOT EXISTS idx_uniq_attempts_terminal
    ON uniq_attempts(status, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_uniq_attempts_source
    ON uniq_attempts(profile_id, source_path, copy_index)
    """,
)


def apply(connection: Connection) -> None:
    """Add Content ID fields to ``uniq_qc`` and create ``uniq_attempts``.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    if connection.has_table("uniq_qc"):
        existing = connection.columns("uniq_qc")
        for name, statement in _COLUMNS:
            if name not in existing:
                connection.execute(statement)
    connection.execute(_ATTEMPTS)
    for statement in _INDEXES:
        connection.execute(statement)


__all__ = ["VERSION", "apply"]
