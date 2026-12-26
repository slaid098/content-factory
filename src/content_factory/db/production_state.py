"""Durable state updates of generic production queue items."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from loguru import logger

from content_factory.db.item_store import (
    _STATE_ITEM,
    EVENT_STATE,
    STATUS_QUEUED,
    STATUS_RUNNING,
    _identity,
    _iso,
    _json_text,
    _load_mapping,
    _require_reason,
    append_event,
    log_rejected_transition,
    validate_json_mapping,
)
from content_factory.schemas.database.port import Connection
from content_factory.utils.fields import require_text as _require_text


def update_state(
    connection: Connection,
    *,
    profile_id: str,
    variant_id: str,
    item_key: str,
    step_id: str,
    owner: str,
    now: datetime,
    state: Mapping[str, Any],
    reason: str,
    event: str = EVENT_STATE,
    data: Mapping[str, Any] | None = None,
) -> bool:
    """Persist a durable state checkpoint of a running row owned by *owner*.

    The lease and status stay untouched so the same worker keeps the row until
    it commits an outcome. The state write and its journal event happen in the
    same transaction; the caller commits or rolls back.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier.
        variant_id: Recipe variant identifier.
        item_key: Stable item key.
        step_id: Step identifier.
        owner: Lease owner that must still hold the row.
        now: Moment of the checkpoint.
        state: Complete new JSON state mapping.
        reason: Non-empty reason journaled with the checkpoint.
        event: Journal event name.
        data: Optional extra JSON details of the event.

    Returns:
        ``True`` when the row was updated and the event appended.
    """
    profile, variant, key, step = _identity(profile_id, variant_id, item_key, step_id)
    lease_owner = _require_text(owner, "owner")
    reason_text = _require_reason(reason)
    event_name = _require_text(event, "event")
    state_norm = validate_json_mapping(state, "state")
    cursor = connection.execute(
        _STATE_ITEM,
        (
            _json_text(state_norm),
            _iso(now),
            profile,
            variant,
            key,
            step,
            STATUS_RUNNING,
            lease_owner,
            _iso(now),
        ),
    )
    if cursor.rowcount != 1:
        log_rejected_transition(
            profile_id=profile,
            variant_id=variant,
            item_key=key,
            step_id=step,
            owner=lease_owner,
            event=event_name,
        )
        return False
    append_event(
        connection,
        profile_id=profile,
        variant_id=variant,
        item_key=key,
        step_id=step,
        event=event_name,
        now=now,
        reason=reason_text,
        data={} if data is None else data,
    )
    return True


def active_server_contracts(connection: Connection, now: datetime) -> set[str]:
    """Return contract ids linked to running rows with a live lease.

    A server referenced by such a generic production item belongs to an active
    worker pass and must not be reaped by recovery. Rows with an expired or
    missing lease are not active; their server follows the usual orphan grace.

    Args:
        connection: Open connection to the operational database.
        now: Current moment used to compare ``lease_until``.

    Returns:
        Contract ids found anywhere in the saved state of active rows.
    """
    rows = connection.execute(
        """
        SELECT state FROM production_items
        WHERE status = ? AND lease_until IS NOT NULL AND lease_until > ?
        """,
        (STATUS_RUNNING, _iso(now)),
    ).fetchall()
    contracts: set[str] = set()
    for row in rows:
        try:
            state = _load_mapping(row["state"])
        except Exception as ex:  # noqa: BLE001 — a broken state row is not proof of a lease
            logger.bind(error=str(ex), error_type=type(ex).__name__).warning(
                "Битое состояние производственного элемента пропущено: {}", ex
            )
            continue
        _collect_contracts(state, contracts)
    return contracts


def _collect_contracts(value: object, out: set[str]) -> None:
    """Collect non-empty ``contract_id`` strings from a nested JSON value."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key == "contract_id" and isinstance(item, str) and item.strip():
                out.add(item.strip())
            elif isinstance(item, Mapping | list | tuple):
                _collect_contracts(item, out)
    elif isinstance(value, list | tuple):
        for item in value:
            if isinstance(item, Mapping | list | tuple):
                _collect_contracts(item, out)


def pending_server_contracts(connection: Connection) -> set[str]:
    """Return contract ids referenced by rows that still wait for work.

    A retained lease must survive as long as any queued or running row of the
    chain carries its contract in state. The query is intentionally broad:
    a contract referenced by any pending step keeps the server alive, while an
    unknown contract never matches.

    Args:
        connection: Open connection to the operational database.

    Returns:
        Contract ids found in the saved state of queued and running rows.
    """
    rows = connection.execute(
        """
        SELECT state FROM production_items
        WHERE status IN (?, ?)
        """,
        (STATUS_QUEUED, STATUS_RUNNING),
    ).fetchall()
    contracts: set[str] = set()
    for row in rows:
        try:
            state = _load_mapping(row["state"])
        except Exception as ex:  # noqa: BLE001 — a broken row keeps no lease proof
            logger.bind(error=str(ex), error_type=type(ex).__name__).warning(
                "Битое состояние ожидающего элемента пропущено: {}", ex
            )
            continue
        _collect_contracts(state, contracts)
    return contracts
