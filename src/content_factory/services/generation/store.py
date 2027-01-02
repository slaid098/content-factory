"""Database-backed state of generation: orders, videos, servers and suppliers.

Every flow of the generation rework reads and writes the ``gen_*`` tables only
through this module. Functions take an open connection and leave the commit to
the caller, so a flow can group its reads and conditional writes into one
transaction. Transitions use ``UPDATE ... WHERE status = ...`` (and
``RETURNING``) instead of read-modify-write: a second flow that lost the race
gets ``False``, ``None`` or an empty list and never repeats the work.

The public surface is re-exported here: order and video operations live in
this file, server lifecycle in :mod:`servers`, supplier state in
:mod:`suppliers`, and the shared records in :mod:`records`.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from content_factory.schemas.database.port import Connection
from content_factory.schemas.generation.new_video import NewVideo
from content_factory.schemas.generation.order import GenOrder
from content_factory.schemas.generation.order_progress import OrderProgress
from content_factory.schemas.generation.server import GenServer
from content_factory.schemas.generation.supplier_state import SupplierState
from content_factory.schemas.generation.video import GenVideo
from content_factory.schemas.generation.video_failure import VideoFailure
from content_factory.services.generation.records import (
    MAX_ATTEMPTS,
    METRICS_RETENTION_DAYS,
    ORDER_DONE,
    ORDER_RUNNING,
    ORDER_STOP_VIDEO_FAILED,
    ORDER_STOPPED,
    REJECT_CHECK,
    REJECT_CLEF,
    SERVER_ACTIVE,
    SERVER_KILLED,
    SERVER_RENTING,
    SERVER_TO_KILL,
    SOURCE_AUTO,
    SOURCE_MANUAL,
    SUPPLIER_ACTIVE,
    SUPPLIER_PAUSED,
    VIDEO_CHECKED_OK,
    VIDEO_DOWNLOADED,
    VIDEO_FAILED,
    VIDEO_QUEUED,
    VIDEO_REJECTED,
    VIDEO_SUBMITTED,
    _choice,
    _int_between,
    _iso,
    _non_negative_int,
    _order_from_row,
    _positive_int,
    _text,
    _video_columns,
    _video_from_row,
    new_video_key,
)
from content_factory.services.generation.servers import (
    activate_server,
    active_server,
    bind_server_contract,
    create_server,
    finish_server_kill,
    get_server,
    live_servers,
    purge_generation_older_than,
    request_server_kill,
    server_supplier_id,
    to_kill_servers,
    touch_server_health,
)
from content_factory.services.generation.suppliers import (
    active_supplier_states,
    ensure_supplier_state,
    force_pause_supplier,
    get_supplier_state,
    record_rent_failure,
    reset_rent_failures,
)

_SEED_MIN = 1
_SEED_MAX = 2**48 - 1
_LENGTH_MIN = 108
_LENGTH_MAX = 132


def _planned_rows(videos: Sequence[NewVideo], count: int) -> list[tuple[object, ...]]:
    """Validate the planned videos and return the rows of ``gen_videos``."""
    plan = tuple(videos)
    if len(plan) != count:
        raise ValueError(f"заказ просит {count} роликов, а план содержит {len(plan)}")
    rows: list[tuple[object, ...]] = []
    seen: set[str] = set()
    for video in plan:
        key = new_video_key() if video.key is None else _text(video.key, "key")
        if key in seen:
            raise ValueError(f"ключ ролика повторяется: {key}")
        seen.add(key)
        rows.append(
            (
                key,
                _text(video.variant_id, "variant_id"),
                _text(video.prompt_key, "prompt_key"),
                _int_between(video.seed, _SEED_MIN, _SEED_MAX, "seed"),
                _int_between(video.length_frames, _LENGTH_MIN, _LENGTH_MAX, "length_frames"),
            )
        )
    return rows


def create_order(
    connection: Connection,
    *,
    supplier_id: str,
    requested: int,
    source: str,
    videos: Sequence[NewVideo],
    now: datetime,
    order_id: str | None = None,
) -> GenOrder:
    """Insert one order and its videos in one transaction.

    Args:
        connection: Open connection to the operational database.
        supplier_id: Supplier that owns the run.
        requested: Number of videos the run plans.
        source: ``manual`` or ``auto``.
        videos: Planned videos; exactly ``requested`` items.
        now: Creation moment.
        order_id: Optional explicit id; a random one is generated otherwise.

    Returns:
        The inserted order.

    Raises:
        ValueError: An argument is invalid, the plan length differs from
            ``requested``, a key repeats or the order id already exists.
    """
    supplier = _text(supplier_id, "supplier_id")
    count = _positive_int(requested, "requested")
    origin = _choice(source, (SOURCE_MANUAL, SOURCE_AUTO), "source")
    rows = _planned_rows(videos, count)
    moment = _iso(now)
    identifier = new_video_key() if order_id is None else _text(order_id, "order_id")
    cursor = connection.execute(
        """
        INSERT INTO gen_orders (id, supplier_id, requested, status, source, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT DO NOTHING
        """,
        (identifier, supplier, count, ORDER_RUNNING, origin, moment),
    )
    if cursor.rowcount != 1:
        raise ValueError(f"заказ уже существует: {identifier}")
    connection.executemany(
        """
        INSERT INTO gen_videos (
            key, order_id, supplier_id, variant_id, prompt_key, seed,
            length_frames, status, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (key, identifier, supplier, variant, prompt, seed, frames, VIDEO_QUEUED, moment)
            for key, variant, prompt, seed, frames in rows
        ],
    )
    return GenOrder(
        id=identifier,
        supplier_id=supplier,
        requested=count,
        status=ORDER_RUNNING,
        source=origin,
        stop_reason=None,
        created_at=moment,
        stopped_at=None,
    )


def get_order(connection: Connection, order_id: str) -> GenOrder | None:
    """Return one order or ``None``."""
    row = connection.execute(
        "SELECT id, supplier_id, requested, status, source, stop_reason, created_at, "
        "stopped_at FROM gen_orders WHERE id = ?",
        (_text(order_id, "order_id"),),
    ).fetchone()
    return None if row is None else _order_from_row(row)


def get_video(connection: Connection, key: str) -> GenVideo | None:
    """Return one video or ``None``."""
    row = connection.execute(
        f"SELECT {_video_columns()} FROM gen_videos WHERE key = ?",
        (_text(key, "key"),),
    ).fetchone()
    return None if row is None else _video_from_row(row)


def order_videos(connection: Connection, order_id: str) -> list[GenVideo]:
    """Return all videos of one order in stable order."""
    rows = connection.execute(
        f"SELECT {_video_columns()} FROM gen_videos WHERE order_id = ? "
        "ORDER BY created_at ASC, key ASC",
        (_text(order_id, "order_id"),),
    ).fetchall()
    return [_video_from_row(row) for row in rows]


def queued_videos(
    connection: Connection,
    *,
    limit: int,
    supplier_id: str | None = None,
) -> list[GenVideo]:
    """Return queued work of running orders in stable order.

    Args:
        connection: Open connection to the operational database.
        limit: Maximum number of videos; zero or less returns nothing.
        supplier_id: Optional supplier filter.

    Returns:
        Queued videos ordered by order and planning time.
    """
    if limit <= 0:
        return []
    conditions = ["v.status = ?", "o.status = ?"]
    params: list[object] = [VIDEO_QUEUED, ORDER_RUNNING]
    if supplier_id is not None:
        conditions.append("v.supplier_id = ?")
        params.append(_text(supplier_id, "supplier_id"))
    params.append(limit)
    rows = connection.execute(
        f"""
        SELECT {_video_columns("v")}
        FROM gen_videos AS v
        JOIN gen_orders AS o ON o.id = v.order_id
        WHERE {" AND ".join(conditions)}
        ORDER BY o.created_at ASC, v.created_at ASC, v.key ASC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return [_video_from_row(row) for row in rows]


def queued_video_count(connection: Connection, *, supplier_id: str | None = None) -> int:
    """Return how many queued videos of running orders are waiting."""
    conditions = ["v.status = ?", "o.status = ?"]
    params: list[object] = [VIDEO_QUEUED, ORDER_RUNNING]
    if supplier_id is not None:
        conditions.append("v.supplier_id = ?")
        params.append(_text(supplier_id, "supplier_id"))
    row = connection.execute(
        f"""
        SELECT COUNT(*)
        FROM gen_videos AS v
        JOIN gen_orders AS o ON o.id = v.order_id
        WHERE {" AND ".join(conditions)}
        """,
        params,
    ).fetchone()
    return 0 if row is None else int(row[0])


def pending_video_count(connection: Connection, *, supplier_id: str) -> int:
    """Return videos of running orders that are not verified raw items yet."""
    row = connection.execute(
        """
        SELECT COUNT(*)
        FROM gen_videos AS v
        JOIN gen_orders AS o ON o.id = v.order_id
        WHERE v.supplier_id = ? AND o.status = ?
          AND v.status IN (?, ?, ?)
        """,
        (
            _text(supplier_id, "supplier_id"),
            ORDER_RUNNING,
            VIDEO_QUEUED,
            VIDEO_SUBMITTED,
            VIDEO_DOWNLOADED,
        ),
    ).fetchone()
    return 0 if row is None else int(row[0])


def assign_server(
    connection: Connection,
    *,
    server_id: str,
    limit: int,
) -> list[GenVideo]:
    """Atomically assign up to ``limit`` unassigned queued videos to a server.

    The conditional ``UPDATE`` is the row claim: a second flow sees the rows
    already assigned and takes the next ones.

    Args:
        connection: Open connection to the operational database.
        server_id: Server that receives the work.
        limit: Maximum number of videos; zero or less assigns nothing.

    Returns:
        Assigned videos, ordered by planning time and key.
    """
    server = _text(server_id, "server_id")
    if limit <= 0:
        return []
    rows = connection.execute(
        f"""
        UPDATE gen_videos
        SET server_id = ?
        WHERE key IN (
            SELECT v.key
            FROM gen_videos AS v
            JOIN gen_orders AS o ON o.id = v.order_id
            WHERE v.status = ? AND v.server_id IS NULL AND o.status = ?
            ORDER BY o.created_at ASC, v.created_at ASC, v.key ASC
            LIMIT ?
        )
          AND status = ? AND server_id IS NULL
        RETURNING {_video_columns()}
        """,
        (server, VIDEO_QUEUED, ORDER_RUNNING, limit, VIDEO_QUEUED),
    ).fetchall()
    assigned = [_video_from_row(row) for row in rows]
    if assigned:
        connection.execute(
            "UPDATE gen_servers SET items_assigned = items_assigned + ? WHERE id = ?",
            (len(assigned), server),
        )
    assigned.sort(key=lambda video: (video.created_at, video.key))
    return assigned


def release_server(connection: Connection, *, server_id: str) -> int:
    """Clear the server binding of its queued videos without an attempt.

    Args:
        connection: Open connection to the operational database.
        server_id: Server that no longer takes submitted work.

    Returns:
        Number of queued videos released.
    """
    cursor = connection.execute(
        "UPDATE gen_videos SET server_id = NULL WHERE server_id = ? AND status = ?",
        (_text(server_id, "server_id"), VIDEO_QUEUED),
    )
    return cursor.rowcount


def mark_submitted(
    connection: Connection,
    *,
    key: str,
    server_id: str,
    prompt_id: str,
    now: datetime,
) -> bool:
    """Move a queued video to ``submitted`` with its server and prompt id."""
    cursor = connection.execute(
        """
        UPDATE gen_videos
        SET status = ?, server_id = ?, prompt_id = ?, submitted_at = ?
        WHERE key = ? AND status = ? AND (server_id IS NULL OR server_id = ?)
        """,
        (
            VIDEO_SUBMITTED,
            _text(server_id, "server_id"),
            _text(prompt_id, "prompt_id"),
            _iso(now),
            _text(key, "key"),
            VIDEO_QUEUED,
            _text(server_id, "server_id"),
        ),
    )
    return cursor.rowcount == 1


def mark_generation_started(connection: Connection, *, key: str, now: datetime) -> bool:
    """Stamp ``generation_started_at`` of a submitted video once."""
    cursor = connection.execute(
        """
        UPDATE gen_videos
        SET generation_started_at = COALESCE(generation_started_at, ?)
        WHERE key = ? AND status = ?
        """,
        (_iso(now), _text(key, "key"), VIDEO_SUBMITTED),
    )
    return cursor.rowcount == 1


def mark_generation_finished(connection: Connection, *, key: str, now: datetime) -> bool:
    """Stamp ``generation_finished_at`` of a submitted video once."""
    cursor = connection.execute(
        """
        UPDATE gen_videos
        SET generation_finished_at = COALESCE(generation_finished_at, ?)
        WHERE key = ? AND status = ?
        """,
        (_iso(now), _text(key, "key"), VIDEO_SUBMITTED),
    )
    return cursor.rowcount == 1


def mark_downloaded(
    connection: Connection,
    *,
    key: str,
    file_path: str,
    size_bytes: int,
    download_ms: int,
    now: datetime,
) -> bool:
    """Move a submitted video to ``downloaded`` and count its server metrics.

    The order becomes ``done`` in the same transaction when this was its last
    video and every video is downloaded or checked.
    """
    path = _text(file_path, "file_path")
    size = _non_negative_int(size_bytes, "size_bytes")
    duration = _non_negative_int(download_ms, "download_ms")
    moment = _iso(now)
    row = connection.execute(
        """
        UPDATE gen_videos
        SET status = ?, file_path = ?, size_bytes = ?, download_ms = ?,
            downloaded_at = ?, generation_finished_at = COALESCE(generation_finished_at, ?)
        WHERE key = ? AND status = ?
        RETURNING order_id, server_id
        """,
        (
            VIDEO_DOWNLOADED,
            path,
            size,
            duration,
            moment,
            moment,
            _text(key, "key"),
            VIDEO_SUBMITTED,
        ),
    ).fetchone()
    if row is None:
        return False
    server_id = None if row[1] is None else str(row[1])
    if server_id is not None:
        connection.execute(
            "UPDATE gen_servers SET items_downloaded = items_downloaded + 1, "
            "bytes = bytes + ? WHERE id = ?",
            (size, server_id),
        )
    _finish_order(connection, str(row[0]))
    return True


def mark_checked_ok(connection: Connection, *, key: str, raw_id: str, now: datetime) -> bool:
    """Move a downloaded video to ``checked_ok`` with its raw pool id."""
    cursor = connection.execute(
        """
        UPDATE gen_videos
        SET status = ?, raw_id = ?, checked_at = ?, reject_reason = NULL
        WHERE key = ? AND status = ?
        """,
        (
            VIDEO_CHECKED_OK,
            _text(raw_id, "raw_id"),
            _iso(now),
            _text(key, "key"),
            VIDEO_DOWNLOADED,
        ),
    )
    return cursor.rowcount == 1


def mark_rejected(
    connection: Connection,
    *,
    key: str,
    reason: str,
    now: datetime,
) -> bool:
    """Move a downloaded video to ``rejected`` with ``check`` or ``clef``."""
    reject_reason = _choice(reason, (REJECT_CHECK, REJECT_CLEF), "reject_reason")
    cursor = connection.execute(
        """
        UPDATE gen_videos
        SET status = ?, reject_reason = ?, checked_at = ?
        WHERE key = ? AND status = ?
        """,
        (VIDEO_REJECTED, reject_reason, _iso(now), _text(key, "key"), VIDEO_DOWNLOADED),
    )
    return cursor.rowcount == 1


def register_video_failure(
    connection: Connection,
    *,
    key: str,
    reason: str,
    now: datetime,
) -> VideoFailure | None:
    """Count one failed attempt of a video and apply the third-failure stop.

    Args:
        connection: Open connection to the operational database.
        key: Video key.
        reason: ComfyUI error or timeout description.
        now: Failure moment.

    Returns:
        The attempt result, or ``None`` when the video is not queued or
        submitted anymore.

    Note:
        The third failure sets the video ``failed``, stops the running order
        with ``video_failed`` and asks the caller for a forced supplier pause.
        Downloaded videos of the order stay untouched.
    """
    failure = _text(reason, "failure_reason")
    video_key = _text(key, "key")
    moment = _iso(now)
    row = connection.execute(
        """
        UPDATE gen_videos
        SET attempts = attempts + 1,
            status = CASE WHEN attempts + 1 >= ? THEN ? ELSE ? END,
            failure_reason = ?,
            server_id = NULL, prompt_id = NULL, submitted_at = NULL,
            generation_started_at = NULL, generation_finished_at = NULL
        WHERE key = ? AND status IN (?, ?)
        RETURNING order_id, attempts, status
        """,
        (
            MAX_ATTEMPTS,
            VIDEO_FAILED,
            VIDEO_QUEUED,
            failure,
            video_key,
            VIDEO_QUEUED,
            VIDEO_SUBMITTED,
        ),
    ).fetchone()
    if row is None:
        return None
    order_id = str(row[0])
    failed = str(row[2]) == VIDEO_FAILED
    if failed:
        connection.execute(
            """
            UPDATE gen_orders
            SET status = ?, stop_reason = ?, stopped_at = ?
            WHERE id = ? AND status = ?
            """,
            (ORDER_STOPPED, ORDER_STOP_VIDEO_FAILED, moment, order_id, ORDER_RUNNING),
        )
    return VideoFailure(
        key=video_key,
        order_id=order_id,
        attempts=int(row[1]),
        failed=failed,
        pause_supplier=failed,
    )


def requeue_server_videos(connection: Connection, *, server_id: str) -> int:
    """Return the submitted videos of a server to ``queued`` without an attempt.

    Unsubmitted queued videos of the same server lose their binding too. The
    attempt counter is never touched: a server failure is not the video's
    fault.
    """
    server = _text(server_id, "server_id")
    cursor = connection.execute(
        """
        UPDATE gen_videos
        SET status = ?, server_id = NULL, prompt_id = NULL, submitted_at = NULL,
            generation_started_at = NULL, generation_finished_at = NULL
        WHERE server_id = ? AND status = ?
        """,
        (VIDEO_QUEUED, server, VIDEO_SUBMITTED),
    )
    requeued = cursor.rowcount
    connection.execute(
        "UPDATE gen_videos SET server_id = NULL WHERE server_id = ? AND status = ?",
        (server, VIDEO_QUEUED),
    )
    return requeued


def downloaded_videos(connection: Connection, *, limit: int) -> list[GenVideo]:
    """Return downloaded videos that the checker has not seen yet."""
    if limit <= 0:
        return []
    rows = connection.execute(
        f"""
        SELECT {_video_columns()}
        FROM gen_videos
        WHERE status = ?
        ORDER BY downloaded_at ASC, key ASC
        LIMIT ?
        """,
        (VIDEO_DOWNLOADED, limit),
    ).fetchall()
    return [_video_from_row(row) for row in rows]


def order_progress(connection: Connection, *, order_id: str) -> OrderProgress | None:
    """Return the downloaded count, active server and last supplier error."""
    row = connection.execute(
        """
        SELECT o.id, o.supplier_id, o.requested, o.status,
               (SELECT COUNT(*) FROM gen_videos AS v
                WHERE v.order_id = o.id AND v.status IN (?, ?, ?)) AS downloaded
        FROM gen_orders AS o
        WHERE o.id = ?
        """,
        (VIDEO_DOWNLOADED, VIDEO_CHECKED_OK, VIDEO_REJECTED, _text(order_id, "order_id")),
    ).fetchone()
    if row is None:
        return None
    supplier_id = str(row[1])
    server = active_server(connection, supplier_id=supplier_id)
    state = get_supplier_state(connection, supplier_id)
    return OrderProgress(
        order_id=str(row[0]),
        supplier_id=supplier_id,
        requested=int(row[2]),
        downloaded=int(row[4]),
        status=str(row[3]),
        active_server_id=None if server is None else server.id,
        last_error=None if state is None else state.last_error,
    )


def _finish_order(connection: Connection, order_id: str) -> None:
    """Mark a running order done when every requested video is downloaded."""
    connection.execute(
        """
        UPDATE gen_orders
        SET status = ?
        WHERE id = ? AND status = ?
          AND requested = (SELECT COUNT(*) FROM gen_videos WHERE order_id = ?)
          AND NOT EXISTS (
              SELECT 1 FROM gen_videos
              WHERE order_id = ? AND status NOT IN (?, ?, ?)
          )
        """,
        (
            ORDER_DONE,
            order_id,
            ORDER_RUNNING,
            order_id,
            order_id,
            VIDEO_DOWNLOADED,
            VIDEO_CHECKED_OK,
            VIDEO_REJECTED,
        ),
    )


__all__ = [
    "MAX_ATTEMPTS",
    "METRICS_RETENTION_DAYS",
    "ORDER_DONE",
    "ORDER_RUNNING",
    "ORDER_STOPPED",
    "ORDER_STOP_VIDEO_FAILED",
    "REJECT_CHECK",
    "REJECT_CLEF",
    "SERVER_ACTIVE",
    "SERVER_KILLED",
    "SERVER_RENTING",
    "SERVER_TO_KILL",
    "SOURCE_AUTO",
    "SOURCE_MANUAL",
    "SUPPLIER_ACTIVE",
    "SUPPLIER_PAUSED",
    "VIDEO_CHECKED_OK",
    "VIDEO_DOWNLOADED",
    "VIDEO_FAILED",
    "VIDEO_QUEUED",
    "VIDEO_REJECTED",
    "VIDEO_SUBMITTED",
    "GenOrder",
    "GenServer",
    "GenVideo",
    "NewVideo",
    "OrderProgress",
    "SupplierState",
    "VideoFailure",
    "activate_server",
    "active_server",
    "active_supplier_states",
    "assign_server",
    "bind_server_contract",
    "create_order",
    "create_server",
    "downloaded_videos",
    "ensure_supplier_state",
    "finish_server_kill",
    "force_pause_supplier",
    "get_order",
    "get_server",
    "get_supplier_state",
    "get_video",
    "live_servers",
    "mark_checked_ok",
    "mark_downloaded",
    "mark_generation_finished",
    "mark_generation_started",
    "mark_rejected",
    "mark_submitted",
    "new_video_key",
    "order_progress",
    "pending_video_count",
    "purge_generation_older_than",
    "queued_video_count",
    "queued_videos",
    "record_rent_failure",
    "register_video_failure",
    "release_server",
    "request_server_kill",
    "requeue_server_videos",
    "reset_rent_failures",
    "server_supplier_id",
    "to_kill_servers",
    "touch_server_health",
]
