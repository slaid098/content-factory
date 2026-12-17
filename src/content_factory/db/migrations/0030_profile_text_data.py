"""Profile prompt, check, topic and title storage of the operational database.

The profile files stay on disk as assets and backups, while the operational
text data becomes editable in the database:

* ``profile_prompts`` keeps prompt cards and ``profile_prompt_versions`` their
  append-only history;
* ``profile_checks`` holds declarative checks with JSON criteria and floors;
* ``profile_topics`` is the anti-repeat topic pool and ``profile_titles`` the
  already used titles keyed by a normalized value;
* ``profile_text_settings`` keeps the writer model and the two recency windows.

The migration also adds nullable provenance columns to ``generator_texts``.
It is portable between SQLite and PostgreSQL and safe to apply twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

VERSION = "0030"

_PROMPTS = """
CREATE TABLE IF NOT EXISTS profile_prompts (
    id {row_id},
    profile_id TEXT NOT NULL,
    role TEXT NOT NULL,
    card_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT,
    updated_at TEXT,
    UNIQUE (profile_id, role, card_id)
)
"""

_PROMPT_VERSIONS = """
CREATE TABLE IF NOT EXISTS profile_prompt_versions (
    id {row_id},
    prompt_id INTEGER NOT NULL REFERENCES profile_prompts(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (prompt_id, version)
)
"""

_CHECKS = """
CREATE TABLE IF NOT EXISTS profile_checks (
    profile_id TEXT NOT NULL,
    check_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    position INTEGER NOT NULL DEFAULT 0,
    name TEXT,
    description TEXT,
    model TEXT,
    reasoning_effort TEXT,
    prompt TEXT,
    criteria TEXT,
    floors TEXT,
    pass_score INTEGER,
    thresholds TEXT,
    params TEXT,
    artifact TEXT,
    frames INTEGER,
    attempts INTEGER,
    timeout_seconds REAL,
    created_at TEXT,
    updated_at TEXT,
    PRIMARY KEY (profile_id, check_id)
)
"""

_TOPICS = """
CREATE TABLE IF NOT EXISTS profile_topics (
    id {row_id},
    profile_id TEXT NOT NULL,
    text TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    last_used_at TEXT,
    use_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT,
    updated_at TEXT,
    UNIQUE (profile_id, text)
)
"""

_TEXT_SETTINGS = """
CREATE TABLE IF NOT EXISTS profile_text_settings (
    profile_id TEXT PRIMARY KEY,
    writer_model TEXT,
    writer_reasoning_effort TEXT,
    topic_window INTEGER NOT NULL DEFAULT 50,
    title_window INTEGER NOT NULL DEFAULT 50,
    updated_at TEXT
)
"""

_TITLES = """
CREATE TABLE IF NOT EXISTS profile_titles (
    id {row_id},
    profile_id TEXT NOT NULL,
    title TEXT NOT NULL,
    title_key TEXT NOT NULL,
    source TEXT NOT NULL,
    run_id TEXT,
    file TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (profile_id, title_key)
)
"""

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_profile_prompts_profile_role "
    "ON profile_prompts(profile_id, role, position, card_id)",
    "CREATE INDEX IF NOT EXISTS idx_profile_prompt_versions_prompt "
    "ON profile_prompt_versions(prompt_id, version)",
    "CREATE INDEX IF NOT EXISTS idx_profile_checks_profile_stage "
    "ON profile_checks(profile_id, stage, position, check_id)",
    "CREATE INDEX IF NOT EXISTS idx_profile_topics_profile_active "
    "ON profile_topics(profile_id, active)",
    "CREATE INDEX IF NOT EXISTS idx_profile_titles_profile_created "
    "ON profile_titles(profile_id, created_at DESC)",
)

_GENERATOR_TEXT_COLUMNS = (
    ("title", "ALTER TABLE generator_texts ADD COLUMN title TEXT"),
    ("topic_id", "ALTER TABLE generator_texts ADD COLUMN topic_id INTEGER"),
    ("topic_text", "ALTER TABLE generator_texts ADD COLUMN topic_text TEXT"),
    ("prompt_card_id", "ALTER TABLE generator_texts ADD COLUMN prompt_card_id TEXT"),
    ("prompt_version", "ALTER TABLE generator_texts ADD COLUMN prompt_version INTEGER"),
    ("check_results", "ALTER TABLE generator_texts ADD COLUMN check_results TEXT"),
)


def apply(connection: Connection) -> None:
    """Create profile text tables and extend the generator text provenance.

    Args:
        connection: Open connection whose backend is SQLite or PostgreSQL.
    """
    row_id = _row_id(connection.dialect)
    for statement in (_PROMPTS, _PROMPT_VERSIONS, _CHECKS, _TOPICS, _TEXT_SETTINGS, _TITLES):
        connection.execute(statement.format(row_id=row_id))
    for statement in _INDEXES:
        connection.execute(statement)
    if not connection.has_table("generator_texts"):
        return
    existing = connection.columns("generator_texts")
    for column, statement in _GENERATOR_TEXT_COLUMNS:
        if column not in existing:
            connection.execute(statement)


def _row_id(dialect: str) -> str:
    """Return the auto-incrementing primary key of the backend."""
    if dialect == "postgres":
        return "INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"
    return "INTEGER PRIMARY KEY AUTOINCREMENT"


__all__ = ["VERSION", "apply"]
