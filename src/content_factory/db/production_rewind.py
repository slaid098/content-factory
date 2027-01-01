"""Return completed production steps whose external contract was lost.

Production steps may share an external resource (for example a rented server)
through the contract recorded in their outputs. When that resource dies, the
steps that already saved outputs referencing its contract cannot run again on
another instance: their rows are reset to ``queued`` so the next pass can use
a new resource and the recipe continues from there.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from loguru import logger

from content_factory.db.item_store import (
    EVENT_RETRY,
    STATUS_DONE,
    STATUS_QUEUED,
    _iso,
    _json_text,
    _load_mapping,
    _require_reason,
    append_event,
)
from content_factory.db.production_state import has_contract
from content_factory.schemas.database.port import Connection
from content_factory.utils.fields import require_text as _require_text


def rewind_contract(
    connection: Connection,
    *,
    profile_id: str,
    variant_id: str,
    item_key: str,
    contract_id: str,
    now: datetime,
    reason: str,
) -> int:
    """Return completed steps that produced *contract_id* to the queue.

    The done rows whose outputs reference the contract (the ``server`` step
    first) are reset to ``queued`` with empty outputs, while the current
    failed step stays queued through ``mark_retry``. The caller commits the
    returned transitions.

    Returns:
        Number of completed step rows returned to the queue.
    """
    profile = _require_text(profile_id, "profile_id")
    variant = _require_text(variant_id, "variant_id")
    key = _require_text(item_key, "item_key")
    contract = _require_text(contract_id, "contract_id")
    reason_text = _require_reason(reason)
    moment = _iso(now)
    rows = connection.execute(
        """
        SELECT step_id, outputs FROM production_items
        WHERE profile_id = ? AND variant_id = ? AND item_key = ? AND status = ?
        """,
        (profile, variant, key, STATUS_DONE),
    ).fetchall()
    rewound = 0
    for row in rows:
        rewound += _rewind_done_row(
            connection,
            row,
            profile=profile,
            variant=variant,
            key=key,
            contract=contract,
            now=now,
            moment=moment,
            reason=reason_text,
        )
    return rewound


def _rewind_done_row(
    connection: Connection,
    row: Any,
    *,
    profile: str,
    variant: str,
    key: str,
    contract: str,
    now: datetime,
    moment: str,
    reason: str,
) -> int:
    """Reset one done row whose outputs reference the lost contract."""
    if not _outputs_reference(row, contract):
        return 0
    step = _require_text(row["step_id"], "step_id")
    cursor = connection.execute(
        """
        UPDATE production_items
        SET status = ?, outputs = ?, state = ?, reason = ?, updated_at = ?,
            lease_owner = NULL, lease_until = NULL, leased_at = NULL
        WHERE profile_id = ? AND variant_id = ? AND item_key = ?
          AND step_id = ? AND status = ?
        """,
        (
            STATUS_QUEUED,
            _json_text({}),
            _json_text({}),
            reason,
            moment,
            profile,
            variant,
            key,
            step,
            STATUS_DONE,
        ),
    )
    if cursor.rowcount != 1:
        return 0
    append_event(
        connection,
        profile_id=profile,
        variant_id=variant,
        item_key=key,
        step_id=step,
        event=EVENT_RETRY,
        now=now,
        reason=reason,
        data={"contract_id": contract},
    )
    return 1


def _outputs_reference(row: Any, contract: str) -> bool:
    """Return whether the saved outputs of one done row use *contract*."""
    try:
        outputs = _load_mapping(row["outputs"])
    except Exception as ex:  # noqa: BLE001 — a broken output row cannot be trusted
        logger.bind(
            contract_id=contract,
            step_id=row["step_id"],
            error=str(ex),
            error_type=type(ex).__name__,
        ).warning("Выходы шага не разобраны при возврате серверного шага в очередь")
        return False
    return has_contract(outputs, contract)


__all__ = ["rewind_contract"]
