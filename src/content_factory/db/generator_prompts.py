"""Scene prompts and attempt seeds actually sent to ComfyUI.

A row is written when ComfyUI accepts a prompt or when an accepted attempt is
adopted from the server history. The primary key includes the attempt, so a
retry keeps the earlier attempt and a repeated save never replaces the first
saved values. Statements go through the shared connection port so SQLite and
PostgreSQL behave the same.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from content_factory.schemas.generator.prompt import PromptProvenance

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection, Row

_COLUMNS = (
    "run_id, profile, file, attempt, prompt_id, look_id, prompt, negative_prompt, seed, created_at"
)

_INSERT = """
INSERT INTO generator_prompts (
    run_id, profile, file, attempt, prompt_id, look_id, prompt,
    negative_prompt, seed, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (run_id, profile, file, attempt) DO NOTHING
"""

_SELECT_BY_ATTEMPT = """
SELECT {columns} FROM generator_prompts
WHERE run_id = ? AND profile = ? AND file = ? AND attempt = ?
"""

_SELECT_BY_PROMPT = """
SELECT {columns} FROM generator_prompts
WHERE run_id = ? AND profile = ? AND file = ? AND prompt_id = ?
ORDER BY attempt DESC
LIMIT 1
"""

_SELECT_BY_PROMPT_AND_ATTEMPT = """
SELECT {columns} FROM generator_prompts
WHERE run_id = ? AND profile = ? AND file = ? AND prompt_id = ? AND attempt = ?
"""


def insert_prompt(connection: Connection, provenance: PromptProvenance) -> None:
    """Insert one prompt row without committing the surrounding transaction.

    Args:
        connection: Open connection to the operational database.
        provenance: Exact graph values of one submitted attempt.
    """
    connection.execute(
        _INSERT,
        (
            provenance.run_id,
            provenance.profile,
            provenance.file,
            provenance.attempt,
            provenance.prompt_id,
            provenance.look_id,
            provenance.prompt,
            provenance.negative_prompt,
            provenance.seed,
            provenance.created_at,
        ),
    )


def save_prompt(connection: Connection, provenance: PromptProvenance) -> None:
    """Insert one prompt row unless the attempt already has one.

    The insert is a no-op on the existing attempt key, so a retry keeps an
    earlier saved prompt and its values.

    Args:
        connection: Open connection to the operational database.
        provenance: Exact graph values of one submitted attempt.
    """
    insert_prompt(connection, provenance)
    connection.commit()


def load_prompt(
    connection: Connection,
    run_id: str,
    profile: str,
    file: str,
    attempt: int,
) -> PromptProvenance | None:
    """Read the prompt row of one exact attempt, or ``None`` when absent."""
    row = connection.execute(
        _SELECT_BY_ATTEMPT.format(columns=_COLUMNS),
        (run_id, profile, file, attempt),
    ).fetchone()
    return None if row is None else _row(row)


def find_prompt(
    connection: Connection,
    run_id: str,
    profile: str,
    file: str,
    prompt_id: str,
    attempt: int | None = None,
) -> PromptProvenance | None:
    """Read the accepted prompt row by item identity and ComfyUI prompt id.

    When *attempt* is known it narrows the lookup to that exact attempt;
    otherwise the newest stored attempt for the prompt id is returned.

    Args:
        connection: Open connection to the operational database.
        run_id: Run of the item.
        profile: Profile of the item.
        file: File name of the item.
        prompt_id: Prompt id stored by the journal row.
        attempt: Accepted attempt number when recorded.

    Returns:
        Stored prompt provenance, or ``None`` when no row matches.
    """
    if attempt is not None:
        row = connection.execute(
            _SELECT_BY_PROMPT_AND_ATTEMPT.format(columns=_COLUMNS),
            (run_id, profile, file, prompt_id, attempt),
        ).fetchone()
    else:
        row = connection.execute(
            _SELECT_BY_PROMPT.format(columns=_COLUMNS),
            (run_id, profile, file, prompt_id),
        ).fetchone()
    return None if row is None else _row(row)


def _row(row: Row) -> PromptProvenance:
    """Build one prompt provenance value from a database row."""
    return PromptProvenance(
        run_id=str(row["run_id"]),
        profile=str(row["profile"]),
        file=str(row["file"]),
        attempt=int(row["attempt"]),
        prompt_id=str(row["prompt_id"]),
        look_id=None if row["look_id"] is None else str(row["look_id"]),
        prompt=str(row["prompt"]),
        negative_prompt=None if row["negative_prompt"] is None else str(row["negative_prompt"]),
        seed=int(row["seed"]),
        created_at=str(row["created_at"]),
    )


__all__ = ["find_prompt", "insert_prompt", "load_prompt", "save_prompt"]
