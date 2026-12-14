"""Own goal of the uniq step.

The ``uniq`` step used to inherit the global generation target, and a stored
row of an old database may still carry ``auto`` with a positive target. Such a
row would start a paid render without the user ever enabling the independent
step, so every old uniq row is normalized to ``manual`` with a zero goal and
threshold. The uniq step is complete at ``stock >= target`` only; the stored
``refill_at`` stays for the compatibility of the table and takes no part in
the decision. A database without the table passes through untouched, and the
update is safe on an empty database and on SQLite and PostgreSQL.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0020"

_NORMALIZE_UNIQ = """
UPDATE step_settings
SET mode = 'manual', target = 0, refill_at = 0
WHERE step = 'uniq'
"""


def apply(connection: Connection) -> None:
    """Reset every stored uniq step to a paused zero goal.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    if not connection.has_table("step_settings"):
        return
    connection.execute(_NORMALIZE_UNIQ)


__all__ = ["VERSION", "apply"]
