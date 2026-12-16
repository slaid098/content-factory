"""Rows, statuses and SQL statements of the generator journal.

The run and item row types, their status vocabulary and the SQL fragments
live together so that the query modules share one definition of the journal.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from content_factory.schemas.generator.journal import LANE_PRODUCERS

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Row

RUNNING = "running"
DONE = "done"
FAILED = "failed"

PLANNED = "planned"
QUEUED = "queued"
DOWNLOADED = "downloaded"
POSTPROCESSING = "postprocessing"
QC_PENDING = "qc_pending"
TEXT_RUNNING = "text_running"
TEXT_READY = "text_ready"
ASSEMBLING = "assembling"
RETRY = "retry"
ITEM_DONE = "done"
ITEM_FAILED = "failed"

_UNFINISHED_RUN_STATUSES = (RUNNING, RETRY)
TERMINAL_ITEM_STATUSES = (ITEM_DONE, ITEM_FAILED)
PENDING_ITEM_STATUSES = (PLANNED, QUEUED)
GENERATION_DONE_STATUSES = (
    DOWNLOADED,
    POSTPROCESSING,
    TEXT_RUNNING,
    TEXT_READY,
    ASSEMBLING,
    ITEM_DONE,
)
IN_FLIGHT_ITEM_STATUSES = (
    QC_PENDING,
    DOWNLOADED,
    TEXT_RUNNING,
    TEXT_READY,
    ASSEMBLING,
)

_KNOWN_RUN_KINDS = tuple(LANE_PRODUCERS)

_RUN_COLUMNS = (
    "run_id, status, profiles, count, content_type, started_at, updated_at, finished_at, error, "
    "run_kind"
)
_ITEM_COLUMNS = (
    "run_id, profile, file, producer, type, look_id, seed, frames, status, "
    "prompt_id, attempt, server_id, source_path, final_path, error, updated_at, "
    "(SELECT r.run_kind FROM generator_runs r WHERE r.run_id = generator_items.run_id) "
    "AS run_kind"
)

_INSERT_RUN = """
INSERT INTO generator_runs (
    run_id, status, profiles, count, content_type, started_at, updated_at,
    finished_at, error, run_kind
) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
"""

_INSERT_ITEM = """
INSERT INTO generator_items (
    run_id, profile, file, producer, type, look_id, seed, frames, status,
    prompt_id, attempt, server_id, source_path, final_path, error, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, NULL, NULL, ?)
ON CONFLICT (run_id, profile, file) DO NOTHING
"""

_FINISH_RUN = """
UPDATE generator_runs
SET status = ?, updated_at = ?, finished_at = ?, error = COALESCE(?, error)
WHERE run_id = ?
"""

_TOUCH_RUN = """
UPDATE generator_runs SET updated_at = ? WHERE run_id = ?
"""

_SUBMITTED = """
UPDATE generator_items
SET status = ?, prompt_id = ?, attempt = ?, server_id = ?, error = NULL,
    updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ?
"""

_DOWNLOADED = """
UPDATE generator_items
SET status = ?, frames = COALESCE(?, frames), source_path = ?, error = NULL, updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ?
  AND status IN ('planned', 'queued', 'downloaded', 'postprocessing', 'retry')
"""

_QC_INSERT = """
INSERT INTO generator_items (
    run_id, profile, file, producer, type, seed, frames, status, attempt,
    source_path, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (run_id, profile, file) DO NOTHING
"""

_QC_PENDING = """
UPDATE generator_items
SET status = ?, seed = COALESCE(?, seed), frames = COALESCE(?, frames),
    source_path = ?, error = NULL, updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ?
  AND status IN ('planned', 'queued', 'qc_pending')
"""

_QC_RELEASE = """
UPDATE generator_items
SET status = ?, frames = COALESCE(?, frames), source_path = ?, error = NULL,
    updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ?
  AND status IN ('planned', 'queued', 'qc_pending')
"""

_QC_RETRY = """
UPDATE generator_items
SET status = 'retry', error = ?, updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ?
  AND status IN (
    'planned', 'queued', 'qc_pending',
    'downloaded', 'text_ready', 'assembling'
  )
"""

_QC_FAIL = """
UPDATE generator_items
SET status = 'failed', error = ?, updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ?
  AND status IN (
    'planned', 'queued', 'retry', 'qc_pending',
    'downloaded', 'text_running', 'text_ready', 'assembling'
  )
"""

_POSTPROCESSING = """
UPDATE generator_items
SET status = ?, final_path = ?, error = NULL, updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ?
"""

_PUBLISHED = """
UPDATE generator_items
SET status = ?, error = NULL, updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ?
"""

_FAILED = """
UPDATE generator_items
SET status = ?, error = ?, updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ?
"""

_RETRY = """
UPDATE generator_items
SET status = ?, source_path = NULL, error = ?, updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ?
  AND status IN ('planned', 'queued', 'retry')
"""

_REQUEUE = """
UPDATE generator_items
SET status = ?, source_path = NULL, error = NULL, updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ?
"""

_CLAIM = """
UPDATE generator_items
SET status = ?, error = NULL, updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ? AND status = ?
"""

_RELEASE = """
UPDATE generator_items
SET status = ?, error = ?, updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ? AND status = ?
"""

_TEXT_READY = """
UPDATE generator_items
SET status = ?, error = NULL, updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ? AND status = ?
"""

_ASSEMBLED = """
UPDATE generator_items
SET status = ?, final_path = ?, error = NULL, updated_at = ?
WHERE run_id = ? AND profile = ? AND file = ? AND status = ?
"""


@dataclass(frozen=True, slots=True)
class GeneratorRunRow:
    """One ``generator_runs`` row exactly as stored."""

    run_id: str
    status: str
    profiles: tuple[str, ...]
    count: int
    content_type: str | None
    started_at: str
    updated_at: str
    finished_at: str | None
    error: str | None
    run_kind: str


@dataclass(frozen=True, slots=True)
class GeneratorItemRow:
    """One ``generator_items`` row exactly as stored."""

    run_id: str
    profile: str
    file: str
    producer: str
    type: str
    look_id: str | None
    seed: int | None
    frames: int | None
    status: str
    prompt_id: str | None
    attempt: int | None
    server_id: str | None
    source_path: str | None
    final_path: str | None
    error: str | None
    updated_at: str
    run_kind: str | None = None


def _run_row(row: Row) -> GeneratorRunRow:
    """Build one run row from a database row."""
    raw = json.loads(str(row["profiles"]))
    profiles = tuple(str(name) for name in raw) if isinstance(raw, list) else ()
    return GeneratorRunRow(
        run_id=str(row["run_id"]),
        status=str(row["status"]),
        profiles=profiles,
        count=int(row["count"]),
        content_type=None if row["content_type"] is None else str(row["content_type"]),
        started_at=str(row["started_at"]),
        updated_at=str(row["updated_at"]),
        finished_at=None if row["finished_at"] is None else str(row["finished_at"]),
        error=None if row["error"] is None else str(row["error"]),
        run_kind=str(row["run_kind"]),
    )


def _item_row(row: Row) -> GeneratorItemRow:
    """Build one item row from a database row."""
    return GeneratorItemRow(
        run_id=str(row["run_id"]),
        profile=str(row["profile"]),
        file=str(row["file"]),
        producer=str(row["producer"]),
        type=str(row["type"]),
        look_id=None if row["look_id"] is None else str(row["look_id"]),
        seed=None if row["seed"] is None else int(row["seed"]),
        frames=None if row["frames"] is None else int(row["frames"]),
        status=str(row["status"]),
        prompt_id=None if row["prompt_id"] is None else str(row["prompt_id"]),
        attempt=None if row["attempt"] is None else int(row["attempt"]),
        server_id=None if row["server_id"] is None else str(row["server_id"]),
        source_path=None if row["source_path"] is None else str(row["source_path"]),
        final_path=None if row["final_path"] is None else str(row["final_path"]),
        error=None if row["error"] is None else str(row["error"]),
        updated_at=str(row["updated_at"]),
        run_kind=None if row["run_kind"] is None else str(row["run_kind"]),
    )
