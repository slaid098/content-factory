"""Shared transaction and daily-stamp scaffold for database retention cleanups.

Each domain keeps its own SQL and file rules; this module owns only the common
transaction handling, the ``runtime_state.last_cleanup_at`` due check and the
safe entry that never raises.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import wraps
from pathlib import Path

from loguru import logger

from content_factory.db.connection import connect, db_exists
from content_factory.schemas.database.port import Connection

INTERVAL = timedelta(hours=24)

CleanupFn = Callable[[Connection, datetime], int]
ErrorType = type[Exception]


@contextmanager
def transaction(
    db_path: Path,
    *,
    error_type: ErrorType,
) -> Iterator[Connection]:
    """Open one cleanup transaction and translate connection errors."""
    try:
        connection = connect(db_path)
    except OSError as ex:
        raise error_type(f"не удалось открыть базу уборки {db_path}: {ex}") from ex
    try:
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def cleanup_if_due(
    db_path: Path,
    now: datetime,
    *,
    cleanup_fn: CleanupFn,
    error_type: ErrorType,
) -> int:
    """Run *cleanup_fn* when the last daily cleanup is at least 24 hours old.

    The due check, the cleanup and the new ``last_cleanup_at`` stamp run in
    one transaction, so a failed cleanup leaves both rows and stamp untouched.
    """
    if not db_exists(db_path):
        return 0
    moment = as_utc(now)
    with transaction(db_path, error_type=error_type) as connection:
        connection.execute(
            """
            INSERT INTO runtime_state (id, last_cleanup_at, updated_at)
            VALUES (1, NULL, ?)
            ON CONFLICT (id) DO NOTHING
            """,
            (moment.isoformat(),),
        )
        row = connection.execute(
            "SELECT last_cleanup_at FROM runtime_state WHERE id = 1"
        ).fetchone()
        stored = None if row is None else row["last_cleanup_at"]
        last = None if stored is None else str(stored)
        due = True
        if last is not None:
            try:
                due = moment - parse_time(last) >= INTERVAL
            except ValueError:
                due = True
        if not due:
            return 0
        if not claim_stamp(connection, last=last, now=moment.isoformat()):
            return 0
        return cleanup_fn(connection, moment)


def cleanup(
    db_path: Path,
    now: datetime,
    *,
    cleanup_fn: CleanupFn,
    error_type: ErrorType,
) -> int:
    """Run *cleanup_fn* in one transaction without writing the daily stamp."""
    moment = as_utc(now)
    with transaction(db_path, error_type=error_type) as connection:
        return cleanup_fn(connection, moment)


def cleanup_safely(
    action: Callable[[], int],
    *,
    caught: tuple[ErrorType, ...],
    failure_message: str,
) -> int:
    """Run *action*, turning a database failure into zero."""
    try:
        return action()
    except caught as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(failure_message)
        return 0


def safe_entry(
    cleanup_fn: Callable[..., int],
    *,
    caught: tuple[ErrorType, ...],
    failure_message: str,
) -> Callable[..., int]:
    """Return a wrapper that runs *cleanup_fn* and turns failures into zero."""

    @wraps(cleanup_fn)
    def run(*args: object, **kwargs: object) -> int:
        return cleanup_safely(
            lambda: cleanup_fn(*args, **kwargs),
            caught=caught,
            failure_message=failure_message,
        )

    return run


def claim_stamp(connection: Connection, *, last: str | None, now: str) -> bool:
    """Write the stamp only when no parallel tick changed it since the read."""
    if last is None:
        condition = "last_cleanup_at IS NULL"
        params: tuple[object, ...] = ()
    else:
        condition = "last_cleanup_at = ?"
        params = (last,)
    cursor = connection.execute(
        f"UPDATE runtime_state SET last_cleanup_at = ? WHERE id = 1 AND {condition}",
        (now, *params),
    )
    return cursor.rowcount > 0


def as_utc(value: datetime) -> datetime:
    """Return an aware UTC datetime, treating a naive one as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def parse_time(value: str) -> datetime:
    """Parse a stored ISO 8601 moment as an aware UTC datetime."""
    return as_utc(datetime.fromisoformat(value))


__all__ = [
    "INTERVAL",
    "CleanupFn",
    "ErrorType",
    "as_utc",
    "claim_stamp",
    "cleanup",
    "cleanup_if_due",
    "cleanup_safely",
    "parse_time",
    "safe_entry",
    "transaction",
]
