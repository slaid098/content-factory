"""Journal rows of generator runs and of every planned item of a run.

A run row appears before the first network call, and every item row appears
before its workflow is submitted. The journal is the single source of truth
about the progress of a run: ``run.json`` stays a report and may be rebuilt
from these rows after a restart. All statements go through the shared
connection port so SQLite and PostgreSQL behave the same.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from content_factory.schemas.generator.journal import (
    LANE_PRODUCERS,
    RUN_KIND_GENERATION,
    RUN_KIND_UNIQ,
    JournalPlanItem,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from content_factory.db.connection import Connection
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
SET status = ?, frames = COALESCE(?, frames), source_path = ?, error = NULL,
    updated_at = ?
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
    'planned', 'queued', 'qc_pending',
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


def insert_run(
    connection: Connection,
    *,
    run_id: str,
    profiles: Sequence[str],
    count: int,
    content_type: str | None,
    now: str,
    run_kind: str = RUN_KIND_GENERATION,
) -> None:
    """Insert the ``running`` row of a run of *run_kind* before any network call."""
    connection.execute(
        _INSERT_RUN,
        (
            run_id,
            RUNNING,
            json.dumps(list(profiles), ensure_ascii=False),
            count,
            content_type,
            now,
            now,
            run_kind,
        ),
    )


def insert_plan(
    connection: Connection,
    run_id: str,
    items: Sequence[JournalPlanItem],
    now: str,
) -> None:
    """Insert planned item rows, ignoring items already journaled."""
    connection.executemany(
        _INSERT_ITEM,
        [
            (
                run_id,
                item.profile,
                item.file,
                item.producer,
                item.type,
                item.look_id,
                item.seed,
                item.frames,
                PLANNED,
                now,
            )
            for item in items
        ],
    )
    connection.execute(_TOUCH_RUN, (now, run_id))


def mark_submitted(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    prompt_id: str,
    attempt: int,
    server_id: str | None,
    now: str,
) -> None:
    """Record the prompt id and attempt immediately after the submit."""
    connection.execute(
        _SUBMITTED,
        (QUEUED, prompt_id, attempt, server_id, now, run_id, profile, file),
    )


def mark_downloaded(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    source_path: str,
    frames: int | None = None,
    now: str,
    text_ready: bool = False,
) -> None:
    """Record the source path and, when measured, the frame count.

    A profile whose pipeline has no ``text`` block has nothing to do between
    the source and the assembly, so its item becomes ``text_ready`` at once
    and the assembly queue picks it up.
    """
    status = TEXT_READY if text_ready else DOWNLOADED
    connection.execute(
        _DOWNLOADED,
        (status, frames, source_path, now, run_id, profile, file),
    )


def mark_qc_pending(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    source_path: str,
    frames: int | None = None,
    producer: str = "uniq",
    content_type: str = "video",
    seed: int | None = None,
    attempt: int | None = None,
    now: str,
) -> None:
    """Journal a uniq source that still waits for its independent QC gate.

    The plan row usually exists and only changes status. The insert heals the
    crash window where the plan was never written, without ever downgrading an
    item that the QC step already released to ``downloaded`` or ``text_ready``.
    """
    connection.execute(
        _QC_INSERT,
        (
            run_id,
            profile,
            file,
            producer,
            content_type,
            seed,
            frames,
            QC_PENDING,
            attempt,
            source_path,
            now,
        ),
    )
    connection.execute(
        _QC_PENDING,
        (QC_PENDING, frames, source_path, now, run_id, profile, file),
    )


def release_qc(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    status: str,
    source_path: str,
    frames: int | None = None,
    now: str,
) -> bool:
    """Release a QC-pending item into the next local queue.

    Args:
        connection: Open connection to the operational database.
        run_id: Run that owns the item.
        profile: Profile identifier such as ``uniq/shorts_ru``.
        file: Item file name.
        status: ``downloaded`` or ``text_ready`` according to the pipeline.
        source_path: Published uniq MP4 of the validated copy.
        frames: Frame count measured by the QC probe.
        now: Moment of the release.

    Returns:
        ``True`` when the item was released or already downstream.
    """
    changed = _transition(
        connection,
        _QC_RELEASE,
        (status, frames, source_path, now, run_id, profile, file),
    )
    if changed:
        return True
    row = connection.execute(
        "SELECT status FROM generator_items WHERE run_id = ? AND profile = ? AND file = ?",
        (run_id, profile, file),
    ).fetchone()
    if row is None:
        return False
    return str(row["status"]) in (
        DOWNLOADED,
        TEXT_RUNNING,
        TEXT_READY,
        ASSEMBLING,
        ITEM_DONE,
    )


def retry_qc_item(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    error: str,
    now: str,
) -> bool:
    """Return a QC item, including an already released one, to its producer."""
    return _transition(connection, _QC_RETRY, (error, now, run_id, profile, file))


def fail_qc_item(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    error: str,
    now: str,
) -> bool:
    """Close a QC item, including an already released one, permanently."""
    return _transition(connection, _QC_FAIL, (error, now, run_id, profile, file))


def claim_text(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    now: str,
    run_kind: str,
    producers: Sequence[str],
    profiles: Sequence[str],
) -> bool:
    """Take one downloaded item of the text lane.

    The status check and the lane predicate live inside the ``UPDATE``: two
    processes cannot claim the same item, and a consumer of another run kind,
    producer or profile block gets ``False``.

    Args:
        connection: Open connection to the operational database.
        run_id: Run that owns the item.
        profile: Profile identifier such as ``dating/profile_2``.
        file: Item file name.
        now: Moment of the claim.
        run_kind: ``generation`` or ``uniq`` lane of the consumer.
        producers: Producers the lane may take.
        profiles: Profiles whose pipeline declares the ``text`` block.

    Returns:
        ``True`` when this call moved the item from ``downloaded`` to
        ``text_running``.
    """
    lane, lane_params = _lane_predicate(run_kind, producers, profiles)
    return _claimed(
        connection,
        run_id=run_id,
        profile=profile,
        file=file,
        expected=DOWNLOADED,
        status=TEXT_RUNNING,
        now=now,
        lane=lane,
        lane_params=lane_params,
    )


def mark_text_ready(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    now: str,
) -> bool:
    """Move a claimed item from ``text_running`` to ``text_ready``."""
    return _transition(
        connection,
        _TEXT_READY,
        (TEXT_READY, now, run_id, profile, file, TEXT_RUNNING),
    )


def release_text(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    error: str,
    now: str,
) -> bool:
    """Return a claimed text item to ``downloaded`` for the next tick."""
    return _transition(
        connection,
        _RELEASE,
        (DOWNLOADED, error, now, run_id, profile, file, TEXT_RUNNING),
    )


def claim_assembly(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    now: str,
    run_kind: str,
    producers: Sequence[str],
    profiles: Sequence[str],
    text_ready: bool = True,
) -> bool:
    """Take one assembly item of the lane.

    A profile with a ``text`` block may only take ``text_ready``; a profile
    without one takes ``downloaded`` directly or the ``text_ready`` marker
    its producer writes when the pipeline has no text step.

    Args:
        connection: Open connection to the operational database.
        run_id: Run that owns the item.
        profile: Profile identifier such as ``dating/profile_2``.
        file: Item file name.
        now: Moment of the claim.
        run_kind: ``generation`` or ``uniq`` lane of the consumer.
        producers: Producers the lane may take.
        profiles: Profiles whose pipeline declares the ``assembly`` block.
        text_ready: Whether the profile pipeline has a ``text`` block.

    Returns:
        ``True`` when this call moved the item to ``assembling``.
    """
    lane, lane_params = _lane_predicate(run_kind, producers, profiles)
    expected = (TEXT_READY,) if text_ready else (DOWNLOADED, TEXT_READY)
    return _claimed_any(
        connection,
        run_id=run_id,
        profile=profile,
        file=file,
        expected=expected,
        status=ASSEMBLING,
        now=now,
        lane=lane,
        lane_params=lane_params,
    )


def mark_assembled(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    final_path: str,
    now: str,
) -> bool:
    """Move a claimed item from ``assembling`` to ``done`` with its final path."""
    return _transition(
        connection,
        _ASSEMBLED,
        (ITEM_DONE, final_path, now, run_id, profile, file, ASSEMBLING),
    )


def release_assembly(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    error: str,
    now: str,
    text_ready: bool = True,
) -> bool:
    """Return a claimed assembly item to its queue for the next tick.

    A profile with a ``text`` block returns the item to ``text_ready``; a
    profile without one returns it to ``downloaded`` so the assembly queue
    keeps the item even if an older producer wrote ``text_ready``.
    """
    target = TEXT_READY if text_ready else DOWNLOADED
    return _transition(
        connection,
        _RELEASE,
        (target, error, now, run_id, profile, file, ASSEMBLING),
    )


def mark_postprocessing(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    final_path: str,
    now: str,
) -> None:
    """Record the final path after the local post-processing."""
    connection.execute(
        _POSTPROCESSING,
        (POSTPROCESSING, final_path, now, run_id, profile, file),
    )


def mark_published(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    now: str,
) -> None:
    """Mark the item done after its publication into the stock."""
    connection.execute(_PUBLISHED, (ITEM_DONE, now, run_id, profile, file))


def mark_failed(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    error: str,
    now: str,
) -> None:
    """Mark the item failed with its reason."""
    connection.execute(_FAILED, (ITEM_FAILED, error, now, run_id, profile, file))


def mark_retry(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    error: str,
    now: str,
) -> None:
    """Keep an item non-terminal until the next producer attempt."""
    connection.execute(_RETRY, (RETRY, error, now, run_id, profile, file))


def requeue(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    now: str,
) -> None:
    """Drop a lost source path and put the item back into the remote queue."""
    connection.execute(_REQUEUE, (QUEUED, now, run_id, profile, file))


def release_stale(
    connection: Connection,
    *,
    now: str,
    stale_before: str,
    error: str,
    run_kind: str,
    producers: Sequence[str],
    profiles: Sequence[str],
    text_profiles: Sequence[str] | None = None,
) -> int:
    """Release claims left by a killed tick of one lane.

    Only items of the given run kind, producer set and applicable profiles are
    touched. ``text_running`` returns to ``downloaded``. ``assembling``
    returns to ``text_ready`` for a profile with a ``text`` block and to
    ``downloaded`` for a profile without one. ``text_profiles=None`` keeps the
    old target for callers that do not distinguish the two assembly queues.

    Args:
        connection: Open connection to the operational database.
        now: Moment of the release.
        stale_before: Claims updated before this moment are stale.
        error: Reason stored on the released item.
        run_kind: ``generation`` or ``uniq`` lane of the consumer.
        producers: Producers the lane may release.
        profiles: Profiles whose pipeline declares the step block.
        text_profiles: Profiles with a ``text`` block, or ``None`` when the
            caller wants every assembly item back in ``text_ready``.

    Returns:
        Number of released items across both queues.
    """
    lane, lane_params = _lane_predicate(run_kind, producers, profiles)
    released = connection.execute(
        f"""
        UPDATE generator_items
        SET status = ?, error = ?, updated_at = ?
        WHERE status = ? AND updated_at < ? AND {lane}
        """,
        (DOWNLOADED, error, now, TEXT_RUNNING, stale_before, *lane_params),
    ).rowcount
    if text_profiles is None:
        released += connection.execute(
            f"""
            UPDATE generator_items
            SET status = ?, error = ?, updated_at = ?
            WHERE status = ? AND updated_at < ? AND {lane}
            """,
            (TEXT_READY, error, now, ASSEMBLING, stale_before, *lane_params),
        ).rowcount
        return released
    if text_profiles:
        placeholders = ", ".join("?" for _ in text_profiles)
        released += connection.execute(
            f"""
            UPDATE generator_items
            SET status = CASE WHEN profile IN ({placeholders}) THEN ? ELSE ? END,
                error = ?, updated_at = ?
            WHERE status = ? AND updated_at < ? AND {lane}
            """,
            (
                *text_profiles,
                TEXT_READY,
                DOWNLOADED,
                error,
                now,
                ASSEMBLING,
                stale_before,
                *lane_params,
            ),
        ).rowcount
    else:
        released += connection.execute(
            f"""
            UPDATE generator_items
            SET status = ?, error = ?, updated_at = ?
            WHERE status = ? AND updated_at < ? AND {lane}
            """,
            (DOWNLOADED, error, now, ASSEMBLING, stale_before, *lane_params),
        ).rowcount
    return released


def list_by_status(
    connection: Connection,
    status: str | Sequence[str],
    limit: int,
    *,
    profile: str | None = None,
    run_kind: str,
    producers: Sequence[str],
    profiles: Sequence[str],
) -> list[GeneratorItemRow]:
    """Return the oldest items of the lane and, optionally, one profile.

    The lane predicate is the same one used by the claims: producers, the run
    kind of the owning run and the profiles whose pipeline declares the step.
    Items without an identifiable run, of another lane or of another pipeline
    are never returned.

    Args:
        connection: Open connection to the operational database.
        status: Item status or statuses to select.
        limit: Maximum number of rows; a non-positive limit selects nothing.
        profile: Profile id to narrow the queue; every applicable profile
            when omitted.
        run_kind: ``generation`` or ``uniq`` lane of the consumer.
        producers: Producers the lane may take.
        profiles: Profiles whose pipeline declares the step block.

    Returns:
        Rows ordered by ``updated_at`` and their identity.
    """
    statuses = _status_tuple(status)
    if limit <= 0 or not statuses:
        return []
    lane, lane_params = _lane_predicate(run_kind, producers, profiles)
    placeholders = ", ".join("?" for _ in statuses)
    params: list[object] = [*statuses, *lane_params]
    condition = f"status IN ({placeholders}) AND {lane}"
    if profile is not None:
        condition += " AND profile = ?"
        params.append(profile)
    params.append(limit)
    rows = connection.execute(
        f"""
        SELECT {_ITEM_COLUMNS} FROM generator_items
        WHERE {condition}
        ORDER BY updated_at, run_id, profile, file
        LIMIT ?
        """,
        tuple(params),
    ).fetchall()
    return [_item_row(row) for row in rows]


def list_profiles_by_status(
    connection: Connection,
    status: str | Sequence[str],
    *,
    run_kind: str,
    producers: Sequence[str],
    profiles: Sequence[str],
) -> list[str]:
    """Return the profiles of the lane that have at least one item of *status*."""
    statuses = _status_tuple(status)
    if not statuses:
        return []
    lane, lane_params = _lane_predicate(run_kind, producers, profiles)
    placeholders = ", ".join("?" for _ in statuses)
    rows = connection.execute(
        f"""
        SELECT DISTINCT profile FROM generator_items
        WHERE status IN ({placeholders}) AND {lane}
        ORDER BY profile
        """,
        (*statuses, *lane_params),
    ).fetchall()
    return [str(row["profile"]) for row in rows]


def list_lane_profiles(
    connection: Connection,
    status: str | Sequence[str],
    *,
    run_kind: str,
    producers: Sequence[str],
) -> list[str]:
    """Return profiles with an item of the lane, without the pipeline filter.

    The service uses this list to find rows of a broken or removed profile:
    such a profile has no readable pipeline, so it cannot be in the applicable
    set, but its items must still be failed and reported instead of silently
    waiting forever.
    """
    statuses = _status_tuple(status)
    if not statuses:
        return []
    lane, lane_params = _lane_base(run_kind, producers)
    placeholders = ", ".join("?" for _ in statuses)
    rows = connection.execute(
        f"""
        SELECT DISTINCT profile FROM generator_items
        WHERE status IN ({placeholders}) AND {lane}
        ORDER BY profile
        """,
        (*statuses, *lane_params),
    ).fetchall()
    return [str(row["profile"]) for row in rows]


def list_orphan_items(connection: Connection, *, limit: int = 50) -> list[GeneratorItemRow]:
    """Return items whose run is missing or has an unknown kind.

    These rows are outside every consumer lane: no claim, release or report
    may touch them. The queue tick logs them, so an orphan is visible instead
    of disappearing behind a JOIN.
    """
    if limit <= 0:
        return []
    placeholders = ", ".join("?" for _ in _KNOWN_RUN_KINDS)
    rows = connection.execute(
        f"""
        SELECT {_ITEM_COLUMNS} FROM generator_items
        WHERE NOT EXISTS (
            SELECT 1 FROM generator_runs
            WHERE generator_runs.run_id = generator_items.run_id
              AND generator_runs.run_kind IN ({placeholders})
        )
        ORDER BY updated_at, run_id, profile, file
        LIMIT ?
        """,
        (*_KNOWN_RUN_KINDS, limit),
    ).fetchall()
    return [_item_row(row) for row in rows]


def count_orphan_items(connection: Connection) -> int:
    """Return the number of items without an identifiable run kind."""
    placeholders = ", ".join("?" for _ in _KNOWN_RUN_KINDS)
    row = connection.execute(
        f"""
        SELECT COUNT(*) FROM generator_items
        WHERE NOT EXISTS (
            SELECT 1 FROM generator_runs
            WHERE generator_runs.run_id = generator_items.run_id
              AND generator_runs.run_kind IN ({placeholders})
        )
        """,
        _KNOWN_RUN_KINDS,
    ).fetchone()
    return 0 if row is None else int(row[0])


def count_in_flight_items(connection: Connection, profile_id: str) -> int:
    """Return uniq run items that still hold a slot of the profile target.

    Only items of ``run_kind = uniq`` count: a generation item of the same
    profile is not a copy that will reach the uniq stock. Failed and terminal
    items are outside :data:`IN_FLIGHT_ITEM_STATUSES` and never hold quota, so
    a terminal failure returns its slot to the next tick.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``uniq/shorts_ru``.

    Returns:
        Number of unfinished non-terminal uniq items of the profile.
    """
    placeholders = ", ".join("?" for _ in IN_FLIGHT_ITEM_STATUSES)
    row = connection.execute(
        f"""
        SELECT COUNT(*) FROM generator_items
        JOIN generator_runs ON generator_runs.run_id = generator_items.run_id
        WHERE generator_items.profile = ? AND generator_runs.run_kind = ?
          AND generator_items.status IN ({placeholders})
        """,
        (profile_id, RUN_KIND_UNIQ, *IN_FLIGHT_ITEM_STATUSES),
    ).fetchone()
    return 0 if row is None else int(row[0])


def finish_run(
    connection: Connection,
    run_id: str,
    status: str,
    *,
    now: str,
    error: str | None = None,
) -> None:
    """Close a run with its final status and reason."""
    connection.execute(_FINISH_RUN, (status, now, now, error, run_id))


def get_run(connection: Connection, run_id: str) -> GeneratorRunRow | None:
    """Return one run row by id, or ``None``."""
    row = connection.execute(
        f"SELECT {_RUN_COLUMNS} FROM generator_runs WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    return None if row is None else _run_row(row)


def list_unfinished_runs(
    connection: Connection,
    *,
    run_kind: str = RUN_KIND_GENERATION,
) -> list[GeneratorRunRow]:
    """Return unfinished runs of *run_kind*, oldest first.

    Recovery resumes only generation runs; a uniq row is closed by the uniq
    flow itself, so an active canary is never mistaken for an interrupted
    generation batch.
    """
    placeholders = ", ".join("?" for _ in _UNFINISHED_RUN_STATUSES)
    rows = connection.execute(
        f"""
        SELECT {_RUN_COLUMNS} FROM generator_runs
        WHERE status IN ({placeholders}) AND run_kind = ?
        ORDER BY started_at, run_id
        """,
        (*_UNFINISHED_RUN_STATUSES, run_kind),
    ).fetchall()
    return [_run_row(row) for row in rows]


def list_items(connection: Connection, run_id: str) -> list[GeneratorItemRow]:
    """Return every item of *run_id* in its planned order."""
    rows = connection.execute(
        f"""
        SELECT {_ITEM_COLUMNS} FROM generator_items
        WHERE run_id = ?
        ORDER BY profile, file
        """,
        (run_id,),
    ).fetchall()
    return [_item_row(row) for row in rows]


def _lane_base(
    run_kind: str,
    producers: Sequence[str],
) -> tuple[str, tuple[object, ...]]:
    """Build the producer and run-kind part of the queue predicate."""
    allowed = LANE_PRODUCERS.get(run_kind)
    if allowed is None:
        raise ValueError(f"неизвестный run_kind очереди: {run_kind!r}")
    selected = tuple(dict.fromkeys(producers))
    if not selected or not set(selected) <= set(allowed):
        raise ValueError(f"продюсеры {selected!r} не принадлежат линии {run_kind!r}")
    placeholders = ", ".join("?" for _ in selected)
    return (
        f"producer IN ({placeholders}) "
        "AND run_id IN (SELECT run_id FROM generator_runs WHERE run_kind = ?)",
        (*selected, run_kind),
    )


def _lane_predicate(
    run_kind: str,
    producers: Sequence[str],
    profiles: Sequence[str],
) -> tuple[str, tuple[object, ...]]:
    """Build the full lane predicate including the pipeline profiles."""
    base, params = _lane_base(run_kind, producers)
    selected = tuple(dict.fromkeys(profiles))
    if not selected:
        return "0 = 1", ()
    placeholders = ", ".join("?" for _ in selected)
    return f"{base} AND profile IN ({placeholders})", (*params, *selected)


def _status_tuple(status: str | Sequence[str]) -> tuple[str, ...]:
    """Return one or several statuses as a tuple."""
    return (status,) if isinstance(status, str) else tuple(status)


def _claimed(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    expected: str,
    status: str,
    now: str,
    lane: str,
    lane_params: tuple[object, ...],
) -> bool:
    """Move one item from *expected* to *status* when it still has the lane."""
    return _transition(
        connection,
        f"{_CLAIM} AND {lane}",
        (status, now, run_id, profile, file, expected, *lane_params),
    )


def _claimed_any(
    connection: Connection,
    *,
    run_id: str,
    profile: str,
    file: str,
    expected: Sequence[str],
    status: str,
    now: str,
    lane: str,
    lane_params: tuple[object, ...],
) -> bool:
    """Move one item from any of *expected* statuses when it still has the lane."""
    placeholders = ", ".join("?" for _ in expected)
    return _transition(
        connection,
        f"""
        UPDATE generator_items
        SET status = ?, error = NULL, updated_at = ?
        WHERE run_id = ? AND profile = ? AND file = ?
          AND status IN ({placeholders}) AND {lane}
        """,
        (status, now, run_id, profile, file, *expected, *lane_params),
    )


def _transition(
    connection: Connection,
    statement: str,
    params: tuple[object, ...],
) -> bool:
    """Run one status transition and report whether it changed a row."""
    return connection.execute(statement, params).rowcount > 0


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


__all__ = [
    "ASSEMBLING",
    "DONE",
    "DOWNLOADED",
    "FAILED",
    "GENERATION_DONE_STATUSES",
    "IN_FLIGHT_ITEM_STATUSES",
    "ITEM_DONE",
    "ITEM_FAILED",
    "PENDING_ITEM_STATUSES",
    "PLANNED",
    "POSTPROCESSING",
    "QUEUED",
    "RETRY",
    "RUNNING",
    "TERMINAL_ITEM_STATUSES",
    "TEXT_READY",
    "TEXT_RUNNING",
    "GeneratorItemRow",
    "GeneratorRunRow",
    "claim_assembly",
    "claim_text",
    "count_in_flight_items",
    "count_orphan_items",
    "finish_run",
    "get_run",
    "insert_plan",
    "insert_run",
    "list_by_status",
    "list_items",
    "list_lane_profiles",
    "list_orphan_items",
    "list_profiles_by_status",
    "list_unfinished_runs",
    "mark_assembled",
    "mark_downloaded",
    "mark_failed",
    "mark_postprocessing",
    "mark_published",
    "mark_retry",
    "mark_submitted",
    "mark_text_ready",
    "release_assembly",
    "release_stale",
    "release_text",
    "requeue",
]
