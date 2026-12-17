"""Full prompt data of profile checks: questions, rubric and criteria prompts.

The 0030 storage kept the check prompt, criteria ids, floors and thresholds.
This migration adds the remaining prompt fields so a check restored from the
database keeps its complete QA card and API contract. It is portable between
SQLite and PostgreSQL and safe to apply twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0031"

_COLUMNS = (
    ("questions", "ALTER TABLE profile_checks ADD COLUMN questions TEXT"),
    ("rubric", "ALTER TABLE profile_checks ADD COLUMN rubric TEXT"),
    ("criteria_prompts", "ALTER TABLE profile_checks ADD COLUMN criteria_prompts TEXT"),
)


def apply(connection: Connection) -> None:
    """Add the missing prompt columns of ``profile_checks`` when absent.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    if not connection.has_table("profile_checks"):
        return
    existing = connection.columns("profile_checks")
    for column, statement in _COLUMNS:
        if column not in existing:
            connection.execute(statement)


__all__ = ["VERSION", "apply"]
