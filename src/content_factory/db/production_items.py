"""Generic production item queue and its append-only transition journal.

A row of ``production_items`` is one step of one item of one recipe variant
of one profile. Its lease fields keep the row of a running pass away from a
concurrent worker, and every transition is written together with a journal
row in the same connection transaction. All statements use the shared ``?``
port, so SQLite and PostgreSQL execute the same SQL.

The queue is independent of the legacy ``generator_items`` journal: release
of stale leases and every transition touch only ``production_items``.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from content_factory.db.item_queries import list_items, list_journal
from content_factory.db.item_store import (
    _CLAIM_ITEM,
    _IDENTITY_COLUMNS,
    _ITEM_COLUMNS,
    _OK_ITEM,
    _REASON_ITEM,
    _RELEASE_STALE_ITEM,
    _STATE_ITEM,
    DEFAULT_LEASE_TTL,
    EVENT_ADVANCED,
    EVENT_DONE,
    EVENT_ENQUEUED,
    EVENT_FAILED,
    EVENT_OK,
    EVENT_REJECTED,
    EVENT_RETRY,
    EVENT_STARTED,
    EVENT_STATE,
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_REJECTED,
    STATUS_RUNNING,
    STATUSES,
    JournalEntry,
    ProductionItem,
    _dump_mapping,
    _identity,
    _insert_row,
    _iso,
    _item_from_row,
    _json_text,
    _key_of_row,
    _load_mapping,
    _require_reason,
    append_event,
    log_rejected_transition,
    validate_json_mapping,
)
from content_factory.schemas.database.port import Connection
from content_factory.utils.fields import require_text as _require_text


def enqueue(
    connection: Connection,
    *,
    profile_id: str,
    variant_id: str,
    item_key: str,
    step_id: str,
    inputs: Mapping[str, Any],
    now: datetime,
    state: Mapping[str, Any] | None = None,
    outputs: Mapping[str, Any] | None = None,
) -> bool:
    """Insert a queued first-step row once and journal ``enqueued``.

    An existing row of the same identity is left unchanged and no duplicate
    event is written.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier.
        variant_id: Recipe variant identifier.
        item_key: Stable item key.
        step_id: First recipe step identifier.
        inputs: JSON mapping of the item inputs.
        now: Moment of enqueue.
        state: Optional initial runtime state mapping.
        outputs: Optional initial outputs mapping, empty by default.

    Returns:
        ``True`` when a new row was inserted, ``False`` for an existing one.

    Raises:
        ValueError: An identity is blank or a JSON field is invalid.
    """
    profile, variant, key, step = _identity(profile_id, variant_id, item_key, step_id)
    inputs_text = _dump_mapping(inputs, "inputs")
    state_text = _dump_mapping({} if state is None else state, "state")
    outputs_text = _dump_mapping({} if outputs is None else outputs, "outputs")
    moment = _iso(now)
    inserted = _insert_row(
        connection,
        profile_id=profile,
        variant_id=variant,
        item_key=key,
        step_id=step,
        status=STATUS_QUEUED,
        inputs=inputs_text,
        outputs=outputs_text,
        state=state_text,
        now=moment,
    )
    if not inserted:
        return False
    append_event(
        connection,
        profile_id=profile,
        variant_id=variant,
        item_key=key,
        step_id=step,
        event=EVENT_ENQUEUED,
        now=now,
        data={},
    )
    return True


def _select_candidates(
    connection: Connection,
    *,
    profile_id: str,
    variant_id: str | None,
    step_id: str | None,
    now: str,
    limit: int,
) -> list[tuple[str, str, str, str]]:
    """Select claimable rows in deterministic order as identity tuples."""
    conditions = ["profile_id = ?"]
    params: list[object] = [profile_id]
    if variant_id is not None:
        conditions.append("variant_id = ?")
        params.append(variant_id)
    if step_id is not None:
        conditions.append("step_id = ?")
        params.append(step_id)
    conditions.append(
        "(status = 'queued' OR (status = 'running' AND (lease_until IS NULL OR lease_until <= ?)))"
    )
    params.append(now)
    params.append(limit)
    rows = connection.execute(
        f"""
        SELECT {_IDENTITY_COLUMNS} FROM production_items
        WHERE {" AND ".join(conditions)}
        ORDER BY created_at, variant_id, item_key, step_id
        LIMIT ?
        """,
        tuple(params),
    ).fetchall()
    return [_key_of_row(row) for row in rows]


def _try_claim_row(
    connection: Connection,
    key: tuple[str, str, str, str],
    *,
    owner: str,
    now: datetime,
    moment: str,
    lease_until: str,
) -> ProductionItem | None:
    """Lease one candidate row and journal ``started`` when the update wins."""
    updated = connection.execute(
        _CLAIM_ITEM,
        (
            STATUS_RUNNING,
            owner,
            lease_until,
            moment,
            moment,
            *key,
            moment,
        ),
    ).rowcount
    if updated != 1:
        return None
    append_event(
        connection,
        profile_id=key[0],
        variant_id=key[1],
        item_key=key[2],
        step_id=key[3],
        event=EVENT_STARTED,
        now=now,
        data={"owner": owner},
    )
    return get_item(
        connection,
        profile_id=key[0],
        variant_id=key[1],
        item_key=key[2],
        step_id=key[3],
    )


def claim(
    connection: Connection,
    *,
    profile_id: str,
    owner: str,
    now: datetime,
    limit: int,
    variant_id: str | None = None,
    step_id: str | None = None,
    lease_ttl: timedelta = DEFAULT_LEASE_TTL,
) -> list[ProductionItem]:
    """Atomically lease up to ``limit`` queued or stale-running rows.

    Each row is taken by its own conditional ``UPDATE`` that requires either
    ``queued`` or an expired lease, so two workers never receive the same
    row. A non-positive limit claims nothing. Every claimed row gets a
    ``started`` journal event in the same connection transaction.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier.
        owner: Lease owner of the claiming worker.
        now: Current moment.
        limit: Maximum number of rows to claim.
        variant_id: Optional variant filter.
        step_id: Optional step filter.
        lease_ttl: Lifetime of the lease; 30 minutes by default.

    Returns:
        Claimed rows in deterministic order.
    """
    if limit <= 0:
        return []
    profile = _require_text(profile_id, "profile_id")
    lease_owner = _require_text(owner, "owner")
    moment = _iso(now)
    lease_until = _iso(now + lease_ttl)
    claimed: list[ProductionItem] = []
    previous_keys: tuple[tuple[str, str, str, str], ...] | None = None
    while len(claimed) < limit:
        candidates = _select_candidates(
            connection,
            profile_id=profile,
            variant_id=variant_id,
            step_id=step_id,
            now=moment,
            limit=limit - len(claimed),
        )
        if not candidates:
            break
        candidate_keys = tuple(candidates)
        if candidate_keys == previous_keys:
            # Another transaction holds the same candidates; their owner will
            # finish or release them, so do not spin inside this pass.
            break
        previous_keys = candidate_keys
        progress = 0
        for key in candidates:
            item = _try_claim_row(
                connection,
                key,
                owner=lease_owner,
                now=now,
                moment=moment,
                lease_until=lease_until,
            )
            if item is None:
                continue
            progress += 1
            claimed.append(item)
            if len(claimed) >= limit:
                break
        if progress == 0:
            # Every candidate changed state between select and update (a
            # parallel worker took it); select the next free rows instead of
            # ending the claim empty-handed.
            continue
    return claimed


def get_item(
    connection: Connection,
    *,
    profile_id: str,
    variant_id: str,
    item_key: str,
    step_id: str,
) -> ProductionItem | None:
    """Return one queue row by its full identity."""
    profile, variant, key, step = _identity(profile_id, variant_id, item_key, step_id)
    row = connection.execute(
        f"""
        SELECT {_ITEM_COLUMNS} FROM production_items
        WHERE profile_id = ? AND variant_id = ? AND item_key = ? AND step_id = ?
        """,
        (profile, variant, key, step),
    ).fetchone()
    return None if row is None else _item_from_row(row)


def _select_stale(
    connection: Connection,
    *,
    now: str,
    profile_id: str | None,
    variant_id: str | None,
    step_id: str | None,
) -> list[tuple[str, str, str, str]]:
    """Select expired running rows in deterministic order."""
    conditions = ["status = ?", "(lease_until IS NULL OR lease_until <= ?)"]
    params: list[object] = [STATUS_RUNNING, now]
    if profile_id is not None:
        conditions.append("profile_id = ?")
        params.append(profile_id)
    if variant_id is not None:
        conditions.append("variant_id = ?")
        params.append(variant_id)
    if step_id is not None:
        conditions.append("step_id = ?")
        params.append(step_id)
    rows = connection.execute(
        f"""
        SELECT {_IDENTITY_COLUMNS} FROM production_items
        WHERE {" AND ".join(conditions)}
        ORDER BY created_at, variant_id, item_key, step_id
        """,
        tuple(params),
    ).fetchall()
    return [_key_of_row(row) for row in rows]


def _release_stale_row(
    connection: Connection,
    key: tuple[str, str, str, str],
    *,
    reason: str,
    now: datetime,
    moment: str,
) -> bool:
    """Return one expired running row to queued and journal ``retry``."""
    updated = connection.execute(
        _RELEASE_STALE_ITEM,
        (
            STATUS_QUEUED,
            reason,
            reason,
            moment,
            *key,
            STATUS_RUNNING,
            moment,
        ),
    ).rowcount
    if updated != 1:
        return False
    append_event(
        connection,
        profile_id=key[0],
        variant_id=key[1],
        item_key=key[2],
        step_id=key[3],
        event=EVENT_RETRY,
        now=now,
        reason=reason,
        data={"stale": True},
    )
    return True


def release_stale(
    connection: Connection,
    *,
    now: datetime,
    reason: str,
    profile_id: str | None = None,
    variant_id: str | None = None,
    step_id: str | None = None,
) -> int:
    """Return running rows with an expired lease to ``queued``.

    Only ``production_items`` is touched; the legacy ``generator_items``
    queue has its own separate release. Each released row gets a ``retry``
    journal event with *reason*.

    Args:
        connection: Open connection to the operational database.
        now: Current moment used to detect expired leases.
        reason: Non-empty reason stored on the row and in the journal.
        profile_id: Optional profile scope.
        variant_id: Optional variant scope.
        step_id: Optional step scope.

    Returns:
        Number of rows returned to the queue.
    """
    reason_text = _require_reason(reason)
    moment = _iso(now)
    rows = _select_stale(
        connection,
        now=moment,
        profile_id=profile_id,
        variant_id=variant_id,
        step_id=step_id,
    )
    released = 0
    for key in rows:
        if _release_stale_row(
            connection,
            key,
            reason=reason_text,
            now=now,
            moment=moment,
        ):
            released += 1
    return released


def _finish_row(
    connection: Connection,
    *,
    profile: str,
    variant: str,
    key: str,
    step: str,
    owner: str,
    now: datetime,
    outputs_norm: Mapping[str, Any],
    rejected_event: str,
) -> bool:
    """Conditionally mark a running row done and journal its ``ok`` event."""
    cursor = connection.execute(
        _OK_ITEM,
        (
            STATUS_DONE,
            _json_text(outputs_norm),
            _iso(now),
            profile,
            variant,
            key,
            step,
            STATUS_RUNNING,
            owner,
        ),
    )
    if cursor.rowcount != 1:
        log_rejected_transition(
            profile_id=profile,
            variant_id=variant,
            item_key=key,
            step_id=step,
            owner=owner,
            event=rejected_event,
        )
        return False
    append_event(
        connection,
        profile_id=profile,
        variant_id=variant,
        item_key=key,
        step_id=step,
        event=EVENT_OK,
        now=now,
        data={"outputs": dict(outputs_norm)},
    )
    return True


def mark_ok(
    connection: Connection,
    *,
    profile_id: str,
    variant_id: str,
    item_key: str,
    step_id: str,
    owner: str,
    now: datetime,
    outputs: Mapping[str, Any],
    final: bool = False,
) -> bool:
    """Finish a running step as ``done`` when its lease still belongs to *owner*.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier.
        variant_id: Recipe variant identifier.
        item_key: Stable item key.
        step_id: Step identifier.
        owner: Lease owner that must still hold the row.
        now: Moment of the transition.
        outputs: JSON mapping stored as the step outputs.
        final: Also journal ``done`` when the step is the last of its chain.

    Returns:
        ``True`` when the row was updated, ``False`` when status or owner
        changed and the write was rejected.
    """
    profile, variant, key, step = _identity(profile_id, variant_id, item_key, step_id)
    lease_owner = _require_text(owner, "owner")
    outputs_norm = validate_json_mapping(outputs, "outputs")
    if not _finish_row(
        connection,
        profile=profile,
        variant=variant,
        key=key,
        step=step,
        owner=lease_owner,
        now=now,
        outputs_norm=outputs_norm,
        rejected_event=EVENT_OK,
    ):
        return False
    if final:
        append_event(
            connection,
            profile_id=profile,
            variant_id=variant,
            item_key=key,
            step_id=step,
            event=EVENT_DONE,
            now=now,
            data={},
        )
    return True


def _mark_reason(
    connection: Connection,
    *,
    status: str,
    event: str,
    profile_id: str,
    variant_id: str,
    item_key: str,
    step_id: str,
    owner: str,
    now: datetime,
    reason: str,
    data: Mapping[str, Any] | None = None,
) -> bool:
    """Apply one conditional non-ok transition together with its journal event."""
    profile, variant, key, step = _identity(profile_id, variant_id, item_key, step_id)
    lease_owner = _require_text(owner, "owner")
    reason_text = _require_reason(reason)
    cursor = connection.execute(
        _REASON_ITEM,
        (
            status,
            reason_text,
            reason_text,
            _iso(now),
            profile,
            variant,
            key,
            step,
            STATUS_RUNNING,
            lease_owner,
        ),
    )
    if cursor.rowcount != 1:
        log_rejected_transition(
            profile_id=profile,
            variant_id=variant,
            item_key=key,
            step_id=step,
            owner=lease_owner,
            event=event,
        )
        return False
    append_event(
        connection,
        profile_id=profile,
        variant_id=variant,
        item_key=key,
        step_id=step,
        event=event,
        now=now,
        reason=reason_text,
        data={} if data is None else data,
    )
    return True


def mark_rejected(
    connection: Connection,
    *,
    profile_id: str,
    variant_id: str,
    item_key: str,
    step_id: str,
    owner: str,
    now: datetime,
    reason: str,
) -> bool:
    """Mark a running step ``rejected`` with its non-empty reason."""
    return _mark_reason(
        connection,
        status=STATUS_REJECTED,
        event=EVENT_REJECTED,
        profile_id=profile_id,
        variant_id=variant_id,
        item_key=item_key,
        step_id=step_id,
        owner=owner,
        now=now,
        reason=reason,
    )


def mark_retry(
    connection: Connection,
    *,
    profile_id: str,
    variant_id: str,
    item_key: str,
    step_id: str,
    owner: str,
    now: datetime,
    reason: str,
) -> bool:
    """Return a running step to ``queued`` with its temporary failure reason."""
    return _mark_reason(
        connection,
        status=STATUS_QUEUED,
        event=EVENT_RETRY,
        profile_id=profile_id,
        variant_id=variant_id,
        item_key=item_key,
        step_id=step_id,
        owner=owner,
        now=now,
        reason=reason,
    )


def mark_failed(
    connection: Connection,
    *,
    profile_id: str,
    variant_id: str,
    item_key: str,
    step_id: str,
    owner: str,
    now: datetime,
    reason: str,
) -> bool:
    """Mark a running step ``failed`` with its permanent failure reason."""
    return _mark_reason(
        connection,
        status=STATUS_FAILED,
        event=EVENT_FAILED,
        profile_id=profile_id,
        variant_id=variant_id,
        item_key=item_key,
        step_id=step_id,
        owner=owner,
        now=now,
        reason=reason,
    )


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
        except Exception:  # noqa: BLE001 — a broken state row is not proof of a lease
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


def _advance_state(
    connection: Connection,
    *,
    profile: str,
    variant: str,
    key: str,
    step: str,
    next_state: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Return validated carried state, or ``None`` when the row is missing."""
    if next_state is not None:
        return validate_json_mapping(next_state, "next_state")
    current = get_item(
        connection,
        profile_id=profile,
        variant_id=variant,
        item_key=key,
        step_id=step,
    )
    return None if current is None else current.state


def _enqueue_next(
    connection: Connection,
    *,
    profile: str,
    variant: str,
    key: str,
    step: str,
    next_step: str,
    next_inputs: Mapping[str, Any],
    next_state: Mapping[str, Any],
    now: datetime,
    moment: str,
) -> None:
    """Insert the next queued step row of the same item and journal it."""
    inserted = _insert_row(
        connection,
        profile_id=profile,
        variant_id=variant,
        item_key=key,
        step_id=next_step,
        status=STATUS_QUEUED,
        inputs=_json_text(next_inputs),
        outputs="{}",
        state=_json_text(next_state),
        now=moment,
    )
    if not inserted:
        return
    append_event(
        connection,
        profile_id=profile,
        variant_id=variant,
        item_key=key,
        step_id=next_step,
        event=EVENT_ENQUEUED,
        now=now,
        data={"from_step": step},
    )


def _advance_values(
    connection: Connection,
    *,
    profile: str,
    variant: str,
    key: str,
    step: str,
    next_state: Mapping[str, Any] | None,
    outputs: Mapping[str, Any],
    next_inputs: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    """Validate carried payload and state, or ``None`` when the row is missing."""
    outputs_norm = validate_json_mapping(outputs, "outputs")
    next_inputs_norm = validate_json_mapping(next_inputs, "next_inputs")
    state_norm = _advance_state(
        connection,
        profile=profile,
        variant=variant,
        key=key,
        step=step,
        next_state=next_state,
    )
    if state_norm is None:
        return None
    return outputs_norm, next_inputs_norm, state_norm


def _journal_next_step(
    connection: Connection,
    *,
    profile: str,
    variant: str,
    key: str,
    step: str,
    next_step: str,
    next_inputs: Mapping[str, Any],
    next_state: Mapping[str, Any],
    now: datetime,
    moment: str,
) -> None:
    """Journal the advance and enqueue the next step row in the same transaction."""
    append_event(
        connection,
        profile_id=profile,
        variant_id=variant,
        item_key=key,
        step_id=step,
        event=EVENT_ADVANCED,
        now=now,
        data={"next_step": next_step},
    )
    _enqueue_next(
        connection,
        profile=profile,
        variant=variant,
        key=key,
        step=step,
        next_step=next_step,
        next_inputs=next_inputs,
        next_state=next_state,
        now=now,
        moment=moment,
    )


def advance(
    connection: Connection,
    *,
    profile_id: str,
    variant_id: str,
    item_key: str,
    step_id: str,
    owner: str,
    now: datetime,
    outputs: Mapping[str, Any],
    next_step_id: str,
    next_inputs: Mapping[str, Any],
    next_state: Mapping[str, Any] | None = None,
) -> bool:
    """Finish a running step and enqueue the next step of the same item.

    The current row becomes ``done`` with saved outputs, the next row of
    ``next_step_id`` is inserted as ``queued`` with carried inputs and state,
    and both transitions are journaled in the same connection transaction.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier.
        variant_id: Recipe variant identifier.
        item_key: Stable item key.
        step_id: Identifier of the running step.
        owner: Lease owner that must still hold the row.
        now: Moment of the transition.
        outputs: JSON mapping stored as the step outputs.
        next_step_id: Identifier of the next recipe step.
        next_inputs: Inputs carried over to the next step row.
        next_state: State carried over; the current state when omitted.

    Returns:
        ``True`` when the current row was updated and the next row was
        enqueued, ``False`` when status or owner changed.
    """
    profile, variant, key, step = _identity(profile_id, variant_id, item_key, step_id)
    lease_owner = _require_text(owner, "owner")
    next_step = _require_text(next_step_id, "next_step_id")
    if next_step == step:
        raise ValueError("следующий шаг должен отличаться от текущего")
    values = _advance_values(
        connection,
        profile=profile,
        variant=variant,
        key=key,
        step=step,
        next_state=next_state,
        outputs=outputs,
        next_inputs=next_inputs,
    )
    if values is None:
        return False
    outputs_norm, next_inputs_norm, state_norm = values
    if not _finish_row(
        connection,
        profile=profile,
        variant=variant,
        key=key,
        step=step,
        owner=lease_owner,
        now=now,
        outputs_norm=outputs_norm,
        rejected_event=EVENT_ADVANCED,
    ):
        return False
    _journal_next_step(
        connection,
        profile=profile,
        variant=variant,
        key=key,
        step=step,
        next_step=next_step,
        next_inputs=next_inputs_norm,
        next_state=state_norm,
        now=now,
        moment=_iso(now),
    )
    return True


__all__ = [
    "DEFAULT_LEASE_TTL",
    "EVENT_ADVANCED",
    "EVENT_DONE",
    "EVENT_ENQUEUED",
    "EVENT_FAILED",
    "EVENT_OK",
    "EVENT_REJECTED",
    "EVENT_RETRY",
    "EVENT_STARTED",
    "EVENT_STATE",
    "STATUSES",
    "STATUS_DONE",
    "STATUS_FAILED",
    "STATUS_QUEUED",
    "STATUS_REJECTED",
    "STATUS_RUNNING",
    "JournalEntry",
    "ProductionItem",
    "advance",
    "append_event",
    "claim",
    "enqueue",
    "get_item",
    "list_items",
    "list_journal",
    "log_rejected_transition",
    "mark_failed",
    "mark_ok",
    "mark_rejected",
    "mark_retry",
    "release_stale",
    "update_state",
    "validate_json_mapping",
]
