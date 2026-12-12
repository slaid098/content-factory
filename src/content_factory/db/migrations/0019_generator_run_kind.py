"""Run kind of a generator journal row.

The ``generator_runs`` journal is shared by ``generate_batch`` and the
independent ``uniq_batch`` step. Without an explicit kind, recovery treats an
active uniq row as an interrupted generation run, rebuilds its plan and closes
it with a generation report. The column marks the owner: recovery resumes only
``generation`` rows, while ``uniq_batch`` closes its own stale rows.

Existing rows predate the independent step, so the default keeps them in the
generation namespace. The column is added only when missing and is therefore
safe on an empty database, a populated one and on SQLite and PostgreSQL.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0019"

_RUN_KIND_COLUMN = (
    "ALTER TABLE generator_runs ADD COLUMN run_kind TEXT NOT NULL DEFAULT 'generation'"
)


def apply(connection: Connection) -> None:
    """Add the run kind to the journal of generator runs.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    if not connection.has_table("generator_runs"):
        return
    if "run_kind" not in connection.columns("generator_runs"):
        connection.execute(_RUN_KIND_COLUMN)


__all__ = ["VERSION", "apply"]
