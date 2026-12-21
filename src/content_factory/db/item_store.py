"""Shared schema constants, JSON helpers and journal writer of production items.

Everything here is used by the queue operations of
:mod:`content_factory.db.production_items`. Statements use the shared ``?``
port and plain TEXT/JSON columns, so SQLite and PostgreSQL execute the same
SQL; times are UTC ISO 8601 strings and non-ok events require a reason.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from loguru import logger

from content_factory.schemas.database.port import Connection, Row
from content_factory.utils.fields import require_text

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_REJECTED = "rejected"
STATUS_FAILED = "failed"
STATUSES = (
    STATUS_QUEUED,
    STATUS_RUNNING,
    STATUS_DONE,
    STATUS_REJECTED,
    STATUS_FAILED,
)

EVENT_ENQUEUED = "enqueued"
EVENT_STARTED = "started"
EVENT_STATE = "state"
EVENT_OK = "ok"
EVENT_REJECTED = "rejected"
EVENT_RETRY = "retry"
EVENT_FAILED = "failed"
EVENT_ADVANCED = "advanced"
EVENT_DONE = "done"

DEFAULT_LEASE_TTL = timedelta(minutes=30)

_REASON_OPTIONAL_EVENTS = frozenset(
    {
        EVENT_ENQUEUED,
        EVENT_STARTED,
        EVENT_OK,
        EVENT_ADVANCED,
        EVENT_DONE,
    }
)

_ITEM_COLUMNS = (
    "profile_id, variant_id, item_key, step_id, status, inputs, outputs, state, "
    "reason, error, lease_owner, lease_until, leased_at, created_at, updated_at"
)
_JOURNAL_COLUMNS = (
    "event_id, profile_id, variant_id, item_key, step_id, event, reason, data, created_at"
)
_IDENTITY_COLUMNS = "profile_id, variant_id, item_key, step_id"

_INSERT_ITEM = """
INSERT INTO production_items (
    profile_id, variant_id, item_key, step_id, status, inputs, outputs, state,
    reason, error, lease_owner, lease_until, leased_at, created_at, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, NULL, ?, ?)
ON CONFLICT (profile_id, variant_id, item_key, step_id) DO NOTHING
"""

_INSERT_JOURNAL = """
INSERT INTO production_item_journal (
    event_id, profile_id, variant_id, item_key, step_id, event, reason, data, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_CLAIM_ITEM = """
UPDATE production_items
SET status = ?, lease_owner = ?, lease_until = ?, leased_at = ?, updated_at = ?,
    reason = NULL, error = NULL
WHERE profile_id = ? AND variant_id = ? AND item_key = ? AND step_id = ?
  AND (
    status = 'queued'
    OR (status = 'running' AND (lease_until IS NULL OR lease_until <= ?))
  )
"""

_OK_ITEM = """
UPDATE production_items
SET status = ?, outputs = ?, reason = NULL, error = NULL,
    lease_owner = NULL, lease_until = NULL, leased_at = NULL, updated_at = ?
WHERE profile_id = ? AND variant_id = ? AND item_key = ? AND step_id = ?
  AND status = ? AND lease_owner = ?
"""

_REASON_ITEM = """
UPDATE production_items
SET status = ?, reason = ?, error = ?,
    lease_owner = NULL, lease_until = NULL, leased_at = NULL, updated_at = ?
WHERE profile_id = ? AND variant_id = ? AND item_key = ? AND step_id = ?
  AND status = ? AND lease_owner = ?
"""

_RELEASE_STALE_ITEM = """
UPDATE production_items
SET status = ?, reason = ?, error = ?,
    lease_owner = NULL, lease_until = NULL, leased_at = NULL, updated_at = ?
WHERE profile_id = ? AND variant_id = ? AND item_key = ? AND step_id = ?
  AND status = ? AND (lease_until IS NULL OR lease_until <= ?)
"""

_STATE_ITEM = """
UPDATE production_items
SET state = ?, updated_at = ?
WHERE profile_id = ? AND variant_id = ? AND item_key = ? AND step_id = ?
  AND status = ? AND lease_owner = ?
  AND (lease_until IS NULL OR lease_until > ?)
"""


@dataclass(frozen=True, slots=True)
class ProductionItem:
    """One step row of one production item exactly as stored."""

    profile_id: str
    variant_id: str
    item_key: str
    step_id: str
    status: str
    inputs: dict[str, Any]
    outputs: dict[str, Any]
    state: dict[str, Any]
    reason: str | None
    error: str | None
    lease_owner: str | None
    lease_until: str | None
    leased_at: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class JournalEntry:
    """One append-only event of a production item."""

    event_id: str
    profile_id: str
    variant_id: str
    item_key: str
    step_id: str
    event: str
    reason: str | None
    data: dict[str, Any]
    created_at: str


def _iso(moment: datetime) -> str:
    """Return *moment* as a UTC ISO 8601 string."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC).isoformat()
    return moment.astimezone(UTC).isoformat()


def _require_reason(reason: object) -> str:
    """Reject a missing or blank reason of a non-ok transition."""
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("причина должна быть непустой строкой")
    return reason


def _normalize_json(value: object, path: str) -> Any:
    """Return a JSON-serializable copy of *value* or raise ``ValueError``."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path}: не число JSON: {value!r}")
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{path}: ключ JSON должен быть строкой")
            result[key] = _normalize_json(item, f"{path}.{key}")
        return result
    if isinstance(value, (list, tuple)):
        return [_normalize_json(item, f"{path}[{index}]") for index, item in enumerate(value)]
    raise ValueError(f"{path}: значение не сериализуется в JSON: {type(value).__name__}")


def validate_json_mapping(value: object, label: str) -> dict[str, Any]:
    """Check that *value* is a JSON mapping and return a normalized copy.

    Raises:
        ValueError: The value is not a mapping, has a non-string key or
            contains a non-JSON value such as ``nan``, a set or a path.
    """
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} должен быть JSON-объектом (mapping)")
    result: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError(f"{label}: ключ JSON должен быть строкой")
        result[key] = _normalize_json(item, f"{label}.{key}")
    return result


def _json_text(mapping: Mapping[str, Any]) -> str:
    """Serialize an already validated mapping."""
    return json.dumps(dict(mapping), ensure_ascii=False, allow_nan=False, sort_keys=True)


def _dump_mapping(value: object, label: str) -> str:
    """Validate and serialize one JSON mapping column."""
    return _json_text(validate_json_mapping(value, label))


def _load_mapping(text: object) -> dict[str, Any]:
    """Parse a JSON text column back into a mapping."""
    if not isinstance(text, str) or not text:
        return {}
    parsed: object = json.loads(text)
    if not isinstance(parsed, Mapping):
        return {}
    return {str(key): item for key, item in parsed.items()}


def _item_from_row(row: Row) -> ProductionItem:
    """Build one queue row from a database row."""
    return ProductionItem(
        profile_id=str(row["profile_id"]),
        variant_id=str(row["variant_id"]),
        item_key=str(row["item_key"]),
        step_id=str(row["step_id"]),
        status=str(row["status"]),
        inputs=_load_mapping(row["inputs"]),
        outputs=_load_mapping(row["outputs"]),
        state=_load_mapping(row["state"]),
        reason=None if row["reason"] is None else str(row["reason"]),
        error=None if row["error"] is None else str(row["error"]),
        lease_owner=None if row["lease_owner"] is None else str(row["lease_owner"]),
        lease_until=None if row["lease_until"] is None else str(row["lease_until"]),
        leased_at=None if row["leased_at"] is None else str(row["leased_at"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _journal_from_row(row: Row) -> JournalEntry:
    """Build one journal entry from a database row."""
    return JournalEntry(
        event_id=str(row["event_id"]),
        profile_id=str(row["profile_id"]),
        variant_id=str(row["variant_id"]),
        item_key=str(row["item_key"]),
        step_id=str(row["step_id"]),
        event=str(row["event"]),
        reason=None if row["reason"] is None else str(row["reason"]),
        data=_load_mapping(row["data"]),
        created_at=str(row["created_at"]),
    )


def _identity(
    profile_id: str,
    variant_id: str,
    item_key: str,
    step_id: str,
) -> tuple[str, str, str, str]:
    """Validate and return a full item identity."""
    return (
        require_text(profile_id, "profile_id"),
        require_text(variant_id, "variant_id"),
        require_text(item_key, "item_key"),
        require_text(step_id, "step_id"),
    )


def _key_of_row(row: Row) -> tuple[str, str, str, str]:
    """Return the validated identity tuple of an identity query row."""
    return (
        str(row["profile_id"]),
        str(row["variant_id"]),
        str(row["item_key"]),
        str(row["step_id"]),
    )


def _insert_row(
    connection: Connection,
    *,
    profile_id: str,
    variant_id: str,
    item_key: str,
    step_id: str,
    status: str,
    inputs: str,
    outputs: str,
    state: str,
    now: str,
) -> bool:
    """Insert one queue row unless its identity already exists."""
    cursor = connection.execute(
        _INSERT_ITEM,
        (
            profile_id,
            variant_id,
            item_key,
            step_id,
            status,
            inputs,
            outputs,
            state,
            now,
            now,
        ),
    )
    return cursor.rowcount > 0


def append_event(
    connection: Connection,
    *,
    profile_id: str,
    variant_id: str,
    item_key: str,
    step_id: str,
    event: str,
    now: datetime,
    reason: str | None = None,
    data: Mapping[str, Any] | None = None,
) -> str:
    """Append one event row of an item to the journal.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier such as ``dating/profile_1``.
        variant_id: Recipe variant identifier.
        item_key: Stable key of the item inside the variant.
        step_id: Recipe step identifier.
        event: Event name such as ``enqueued`` or ``rejected``.
        now: Moment of the event.
        reason: Non-empty reason; mandatory for every non-ok event.
        data: JSON mapping with event details.

    Returns:
        The generated event id.

    Raises:
        ValueError: The event name, reason or data is invalid.
    """
    profile, variant, key, step = _identity(profile_id, variant_id, item_key, step_id)
    event_name = require_text(event, "event")
    if event_name not in _REASON_OPTIONAL_EVENTS:
        reason = _require_reason(reason)
    data_text = _dump_mapping({} if data is None else data, "data")
    event_id = uuid4().hex
    connection.execute(
        _INSERT_JOURNAL,
        (
            event_id,
            profile,
            variant,
            key,
            step,
            event_name,
            reason,
            data_text,
            _iso(now),
        ),
    )
    return event_id


def log_rejected_transition(
    *,
    profile_id: str,
    variant_id: str,
    item_key: str,
    step_id: str,
    owner: str,
    event: str,
) -> None:
    """Log a conditional transition that lost its row to another lease owner."""
    logger.bind(
        profile_id=profile_id,
        variant_id=variant_id,
        item_key=item_key,
        step_id=step_id,
        owner=owner,
        event=event,
    ).warning(
        "Переход {} отклонён: строка элемента {} уже сменила статус или владельца",
        event,
        item_key,
    )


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
    "append_event",
    "log_rejected_transition",
    "validate_json_mapping",
]
