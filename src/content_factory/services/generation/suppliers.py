"""Supplier pause mode, goal and failure counters of the generation rework.

The row is created paused: generation never starts on its own. An existing row
keeps its goal, threshold and mode unless a caller forces a pause or resets the
failed rent streak.
"""

from __future__ import annotations

from datetime import datetime

from content_factory.schemas.database.port import Connection
from content_factory.schemas.generation.supplier_state import SupplierState
from content_factory.services.generation.records import (
    SUPPLIER_ACTIVE,
    SUPPLIER_PAUSED,
    _iso,
    _non_negative_int,
    _state_from_row,
    _text,
)


def active_supplier_states(connection: Connection) -> list[SupplierState]:
    """Return suppliers whose automatic top-up is not paused."""
    rows = connection.execute(
        "SELECT supplier_id, mode, target, threshold, pause_reason, last_error, "
        "rent_fail_streak, updated_at FROM gen_supplier_state "
        "WHERE mode = ? ORDER BY supplier_id ASC",
        (SUPPLIER_ACTIVE,),
    ).fetchall()
    return [_state_from_row(row) for row in rows]


def get_supplier_state(connection: Connection, supplier_id: str) -> SupplierState | None:
    """Return the state row of one supplier or ``None``."""
    row = connection.execute(
        "SELECT supplier_id, mode, target, threshold, pause_reason, last_error, "
        "rent_fail_streak, updated_at FROM gen_supplier_state WHERE supplier_id = ?",
        (_text(supplier_id, "supplier_id"),),
    ).fetchone()
    return None if row is None else _state_from_row(row)


def force_pause_supplier(
    connection: Connection,
    *,
    supplier_id: str,
    reason: str,
    error: str,
    now: datetime,
) -> SupplierState:
    """Put a supplier into ``paused`` with its pause reason and last error."""
    supplier = _text(supplier_id, "supplier_id")
    moment = _iso(now)
    connection.execute(
        """
        INSERT INTO gen_supplier_state (
            supplier_id, mode, target, threshold, pause_reason, last_error,
            rent_fail_streak, updated_at
        )
        VALUES (?, ?, 0, 0, ?, ?, 0, ?)
        ON CONFLICT(supplier_id) DO UPDATE SET
            mode = excluded.mode,
            pause_reason = excluded.pause_reason,
            last_error = excluded.last_error,
            updated_at = excluded.updated_at
        """,
        (
            supplier,
            SUPPLIER_PAUSED,
            _text(reason, "pause_reason"),
            _text(error, "last_error"),
            moment,
        ),
    )
    state = get_supplier_state(connection, supplier)
    if state is None:
        raise RuntimeError(f"состояние поставщика не записано: {supplier}")
    return state


def ensure_supplier_state(
    connection: Connection,
    *,
    supplier_id: str,
    target: int,
    threshold: int,
    now: datetime,
) -> SupplierState:
    """Create the paused state row of a supplier once and return it.

    An existing row keeps its mode, goal, threshold and counters.
    """
    supplier = _text(supplier_id, "supplier_id")
    connection.execute(
        """
        INSERT INTO gen_supplier_state (
            supplier_id, mode, target, threshold, rent_fail_streak, updated_at
        )
        VALUES (?, ?, ?, ?, 0, ?)
        ON CONFLICT(supplier_id) DO NOTHING
        """,
        (
            supplier,
            SUPPLIER_PAUSED,
            _non_negative_int(target, "target"),
            _non_negative_int(threshold, "threshold"),
            _iso(now),
        ),
    )
    state = get_supplier_state(connection, supplier)
    if state is None:
        raise RuntimeError(f"состояние поставщика не записано: {supplier}")
    return state


def record_rent_failure(connection: Connection, *, supplier_id: str, now: datetime) -> int:
    """Increment and return the failed rent streak of a supplier."""
    row = connection.execute(
        """
        INSERT INTO gen_supplier_state (
            supplier_id, mode, target, threshold, rent_fail_streak, updated_at
        )
        VALUES (?, ?, 0, 0, 1, ?)
        ON CONFLICT(supplier_id) DO UPDATE SET
            rent_fail_streak = gen_supplier_state.rent_fail_streak + 1,
            updated_at = excluded.updated_at
        RETURNING rent_fail_streak
        """,
        (_text(supplier_id, "supplier_id"), SUPPLIER_PAUSED, _iso(now)),
    ).fetchone()
    if row is None:
        raise RuntimeError("не удалось увеличить счётчик неудачных аренд")
    return int(row[0])


def reset_rent_failures(connection: Connection, *, supplier_id: str, now: datetime) -> None:
    """Reset the failed rent streak of a supplier after a successful rent."""
    connection.execute(
        "UPDATE gen_supplier_state SET rent_fail_streak = 0, updated_at = ? WHERE supplier_id = ?",
        (_iso(now), _text(supplier_id, "supplier_id")),
    )
