"""Exact scene prompts and attempt seeds sent to ComfyUI.

One row belongs to one submitted generation attempt and keeps the exact node
8 text, optional node 9 negative prompt and node 11 seed that were posted to
ComfyUI. The primary key includes the attempt, so a retry never overwrites an
earlier attempt, and repeated writes of the same attempt preserve the first
saved values. The statements are portable between SQLite and PostgreSQL and
safe to apply twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0032"

_GENERATOR_PROMPTS = """
CREATE TABLE IF NOT EXISTS generator_prompts (
    run_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    file TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    prompt_id TEXT NOT NULL,
    look_id TEXT,
    prompt TEXT NOT NULL,
    negative_prompt TEXT,
    seed NUMERIC(20,0) NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, profile, file, attempt)
)
"""

_PROMPT_INDEX = """
CREATE INDEX IF NOT EXISTS idx_generator_prompts_item_prompt
ON generator_prompts (run_id, profile, file, prompt_id)
"""

_PROMPT_ID_INDEX = """
CREATE INDEX IF NOT EXISTS idx_generator_prompts_prompt_id
ON generator_prompts (prompt_id)
"""


def apply(connection: Connection) -> None:
    """Create the prompt provenance table with its lookup indexes.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_GENERATOR_PROMPTS)
    connection.execute(_PROMPT_INDEX)
    connection.execute(_PROMPT_ID_INDEX)


__all__ = ["VERSION", "apply"]
