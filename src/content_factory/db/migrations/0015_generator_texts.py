"""Provenance of accepted text cards: prompt hashes, models and Jade verdict.

One row belongs to one generator item and keeps the same card JSON the text
step saved to ``text/<stem>.json``. The verdict columns stay ``NULL`` for a
profile without the Jade gate. The primary key repeats the item identity, so a
repeated tick cannot overwrite the first accepted card of an item. The
statements are portable between SQLite and PostgreSQL and safe to apply twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0015"

_GENERATOR_TEXTS = """
CREATE TABLE IF NOT EXISTS generator_texts (
    run_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    file TEXT NOT NULL,
    stock_stem TEXT NOT NULL,
    text_json TEXT NOT NULL,
    writer_model TEXT NOT NULL,
    judge_model TEXT,
    prompt_sha256 TEXT NOT NULL,
    rubric_sha256 TEXT,
    verdict_score INTEGER,
    verdict_scores TEXT,
    verdict_reasons TEXT,
    verdict_failed TEXT,
    attempts INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, profile, file)
)
"""

_STEM_INDEX = """
CREATE INDEX IF NOT EXISTS idx_generator_texts_stem
ON generator_texts (stock_stem)
"""

_PROFILE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_generator_texts_profile_created
ON generator_texts (profile, created_at DESC)
"""


def apply(connection: Connection) -> None:
    """Create the text provenance table with its lookup indexes.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    connection.execute(_GENERATOR_TEXTS)
    connection.execute(_STEM_INDEX)
    connection.execute(_PROFILE_INDEX)


__all__ = ["VERSION", "apply"]
