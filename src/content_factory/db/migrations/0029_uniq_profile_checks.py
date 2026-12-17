"""Compact results and reasons of profile checks of uniq copies.

The QC row and the compact attempt record keep the JSON list of check
outcomes and the first failure reason next to the Content ID fields. The
migration is additive and idempotent on SQLite and PostgreSQL.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0029"

_QC_COLUMNS = (
    ("check_results", "ALTER TABLE uniq_qc ADD COLUMN check_results TEXT"),
    ("check_reason", "ALTER TABLE uniq_qc ADD COLUMN check_reason TEXT"),
)

_ATTEMPT_COLUMNS = (
    ("check_results", "ALTER TABLE uniq_attempts ADD COLUMN check_results TEXT"),
    ("check_reason", "ALTER TABLE uniq_attempts ADD COLUMN check_reason TEXT"),
)


def apply(connection: Connection) -> None:
    """Add check result fields to ``uniq_qc`` and ``uniq_attempts``."""
    for table, columns in (
        ("uniq_qc", _QC_COLUMNS),
        ("uniq_attempts", _ATTEMPT_COLUMNS),
    ):
        if not connection.has_table(table):
            continue
        existing = connection.columns(table)
        for name, statement in columns:
            if name not in existing:
                connection.execute(statement)


__all__ = ["VERSION", "apply"]
