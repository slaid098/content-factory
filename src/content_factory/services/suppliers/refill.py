"""Raw-pool refill of suppliers through the shared production item queue.

For every supplier variant the available raw items are the rows without any
claim; pending items are the distinct queued or running item keys of the
``supplier/<id>`` owner. A variant is refilled when its available raw stock is
at or below ``refill_at`` and available plus pending has not reached
``target``. New keys continue the monotonic ``refill-<seq:06d>`` sequence so
rejected or failed items are replaced rather than reused.

A supplier with any explicitly stored ``manual`` step is paused: the refill
does not enqueue its recipe, so no server is rented and no raw row is written.
Reset of the step restores ``auto`` and the sequence continues without a gap.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from content_factory.db.item_store import STATUS_QUEUED, STATUS_RUNNING
from content_factory.db.steps import get_stored_settings
from content_factory.schemas.database.port import Connection, Row
from content_factory.schemas.steps.settings import StepMode
from content_factory.schemas.suppliers.registry import SupplierInfo, supplier_owner_id
from content_factory.services.cubes import EnqueueItem, enqueue_items
from content_factory.services.suppliers.registry import list_suppliers

_SUPPLIER_KEY_RE = re.compile(r"^refill-(\d+)$")


def run_supplier_refill(
    connection: Connection,
    data_dir: Path,
    *,
    suppliers: Iterable[SupplierInfo] | None = None,
    now: datetime | None = None,
) -> int:
    """Refill raw-pool goals of the selected suppliers and return created rows.

    Args:
        connection: Open connection to the operational database.
        data_dir: Runtime data directory used to list suppliers when omitted.
        suppliers: Optional supplier infos; listed from *data_dir* when absent.
        now: Moment of the enqueue; defaults to UTC now.

    Returns:
        Number of newly enqueued production item rows.
    """
    moment = now or datetime.now(UTC)
    items = tuple(suppliers) if suppliers is not None else list_suppliers(data_dir)
    created = 0
    for supplier in items:
        if supplier_paused(connection, supplier):
            logger.bind(supplier=supplier.id).debug(
                "Добор поставщика {} пропущен: шаг на паузе", supplier.id
            )
            continue
        created += _refill_supplier(connection, supplier, moment)
    return created


def supplier_paused(connection: Connection, supplier: SupplierInfo) -> bool:
    """Return whether any supplier step was explicitly paused.

    An unconfigured supplier step is not a pause: the refill keeps its
    historical behaviour until an operator pauses a step or the guard trips
    it. A stored ``manual`` mode blocks the whole supplier recipe, because the
    remaining steps cannot finish the chain automatically.
    """
    owner = supplier_owner_id(supplier.id)
    for variant in supplier.variants.values():
        for step in variant.steps:
            settings = get_stored_settings(connection, owner, step.id)
            if settings is not None and settings.mode is StepMode.MANUAL:
                return True
    return False


def _refill_supplier(connection: Connection, supplier: SupplierInfo, now: datetime) -> int:
    """Refill every variant of one supplier and return created rows."""
    owner = supplier_owner_id(supplier.id)
    variants = list(supplier.variants.values())
    created = 0
    for variant_id in supplier.variants:
        available = available_raw_count(connection, supplier.id, variant_id)
        pending = pending_item_count(connection, owner, variant_id)
        if available > supplier.refill_at or available + pending >= supplier.target:
            continue
        deficit = supplier.target - available - pending
        if deficit <= 0:
            continue
        start = next_supplier_seq(connection, owner, variant_id) + 1
        batch = [
            EnqueueItem(item_key=f"refill-{seq:06d}", inputs={})
            for seq in range(start, start + deficit)
        ]
        if not batch:
            continue
        report = enqueue_items(
            connection,
            owner,
            variants,
            batch,
            now,
            selected_variants=[variant_id],
        )
        created += report.created
    return created


def available_raw_count(connection: Connection, supplier_id: str, variant_id: str) -> int:
    """Return raw items of the supplier variant with no claim at all."""
    row = connection.execute(
        """
        SELECT COUNT(*) FROM raw_items r
        WHERE r.supplier_id = ? AND r.variant_id = ?
          AND NOT EXISTS (SELECT 1 FROM raw_claims c WHERE c.raw_id = r.raw_id)
        """,
        (supplier_id, variant_id),
    ).fetchone()
    return 0 if row is None else int(row[0])


def pending_item_count(connection: Connection, owner_id: str, variant_id: str) -> int:
    """Return distinct queued or running item keys of one supplier variant."""
    row = connection.execute(
        """
        SELECT COUNT(DISTINCT item_key) FROM production_items
        WHERE profile_id = ? AND variant_id = ? AND status IN (?, ?)
        """,
        (owner_id, variant_id, STATUS_QUEUED, STATUS_RUNNING),
    ).fetchone()
    return 0 if row is None else int(row[0])


def next_supplier_seq(connection: Connection, owner_id: str, variant_id: str) -> int:
    """Return the largest existing supplier refill suffix, zero when absent."""
    rows = connection.execute(
        """
        SELECT DISTINCT item_key FROM production_items
        WHERE profile_id = ? AND variant_id = ? AND item_key LIKE 'refill-%'
        """,
        (owner_id, variant_id),
    ).fetchall()
    return _max_suffix(rows, _SUPPLIER_KEY_RE)


def _max_suffix(rows: Iterable[Row], pattern: re.Pattern[str]) -> int:
    """Return the largest numeric suffix matching *pattern* or zero."""
    largest = 0
    for row in rows:
        value = str(row[0])
        match = pattern.fullmatch(value)
        if match is None:
            continue
        largest = max(largest, int(match.group(1)))
    return largest


__all__ = [
    "available_raw_count",
    "next_supplier_seq",
    "pending_item_count",
    "run_supplier_refill",
    "supplier_paused",
]
