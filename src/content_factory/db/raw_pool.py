"""Raw pool storage and atomic claim access.

The raw pool is intentionally separate from ``content/``: rows describe
supplier files stored under ``data_dir/raw`` and per-profile claims of those
files. Nothing here is visible to stock or delivery scans.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from content_factory.schemas.database.port import Connection


@dataclass(frozen=True, slots=True)
class RawItem:
    """One raw supplier file in the pool."""

    raw_id: str
    supplier_id: str
    variant_id: str
    content_type: str
    path: str
    meta: dict[str, Any]
    created_at: str


@dataclass(frozen=True, slots=True)
class RawClaim:
    """One profile/variant/item claim of a raw item."""

    raw_id: str
    profile_id: str
    variant_id: str
    item_key: str
    claim_index: int
    created_at: str


@dataclass(frozen=True, slots=True)
class RawClaimBinding:
    """A raw item together with the claim binding that selected it."""

    raw_id: str
    supplier_id: str
    variant_id: str
    content_type: str
    path: str
    meta: dict[str, Any]
    created_at: str
    profile_id: str
    item_key: str
    claim_index: int


def _iso(now: datetime) -> str:
    """Return an ISO timestamp string for *now*."""
    return now.isoformat()


def _meta_text(meta: Mapping[str, Any] | None) -> str:
    """Serialize raw item metadata as canonical JSON text."""
    if meta is None:
        return "{}"
    return json.dumps(dict(meta), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _raw_item_from_row(row: Any) -> RawItem:
    """Build a RawItem from a database row."""
    meta_text = row[5]
    meta = json.loads(meta_text) if meta_text else {}
    if not isinstance(meta, dict):
        meta = {}
    return RawItem(
        raw_id=str(row[0]),
        supplier_id=str(row[1]),
        variant_id=str(row[2]),
        content_type=str(row[3]),
        path=str(row[4]),
        meta=meta,
        created_at=str(row[6]),
    )


def _claim_from_row(row: Any) -> RawClaim:
    """Build a RawClaim from a database row."""
    return RawClaim(
        raw_id=str(row[0]),
        profile_id=str(row[1]),
        variant_id=str(row[2]),
        item_key=str(row[3]),
        claim_index=int(row[4]),
        created_at=str(row[5]),
    )


_RAW_COLUMNS = "raw_id, supplier_id, variant_id, content_type, path, meta, created_at"
_CLAIM_COLUMNS = "raw_id, profile_id, variant_id, item_key, claim_index, created_at"
_BINDING_SELECT = """
    SELECT r.raw_id, r.supplier_id, r.variant_id, r.content_type, r.path,
           r.meta, r.created_at, c.profile_id, c.item_key, c.claim_index
    FROM raw_claims c
    JOIN raw_items r ON r.raw_id = c.raw_id
"""


def _binding_from_row(row: Any) -> RawClaimBinding:
    """Build a binding from a joined raw item and claim row."""
    meta_text = row[5]
    meta = json.loads(meta_text) if meta_text else {}
    if not isinstance(meta, dict):
        meta = {}
    return RawClaimBinding(
        raw_id=str(row[0]),
        supplier_id=str(row[1]),
        variant_id=str(row[2]),
        content_type=str(row[3]),
        path=str(row[4]),
        meta=meta,
        created_at=str(row[6]),
        profile_id=str(row[7]),
        item_key=str(row[8]),
        claim_index=int(row[9]),
    )


def insert_raw_item(
    connection: Connection,
    *,
    raw_id: str,
    supplier_id: str,
    variant_id: str,
    content_type: str,
    path: str,
    meta: Mapping[str, Any] | None = None,
    now: datetime,
) -> RawItem:
    """Insert a raw item idempotently by ``raw_id`` and return the stored row."""
    connection.execute(
        """
        INSERT INTO raw_items
            (raw_id, supplier_id, variant_id, content_type, path, meta, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(raw_id) DO NOTHING
        """,
        (
            raw_id,
            supplier_id,
            variant_id,
            content_type,
            path,
            _meta_text(meta),
            _iso(now),
        ),
    )
    item = get_raw_item(connection, raw_id)
    if item is None:
        raise RuntimeError(f"raw item {raw_id!r} is missing after insert")
    return item


def get_raw_item(connection: Connection, raw_id: str) -> RawItem | None:
    """Return one raw item by id."""
    row = connection.execute(
        f"SELECT {_RAW_COLUMNS} FROM raw_items WHERE raw_id = ?",
        (raw_id,),
    ).fetchone()
    return None if row is None else _raw_item_from_row(row)


def list_raw_items(
    connection: Connection,
    *,
    supplier_id: str | None = None,
    supplier_variant_id: str | None = None,
    content_type: str | None = None,
) -> list[RawItem]:
    """List raw items filtered by supplier, supplier variant and content type."""
    conditions: list[str] = []
    params: list[object] = []
    if supplier_id is not None:
        conditions.append("supplier_id = ?")
        params.append(supplier_id)
    if supplier_variant_id is not None:
        conditions.append("variant_id = ?")
        params.append(supplier_variant_id)
    if content_type is not None:
        conditions.append("content_type = ?")
        params.append(content_type)
    where = "" if not conditions else f" WHERE {' AND '.join(conditions)}"
    rows = connection.execute(
        f"""
        SELECT {_RAW_COLUMNS} FROM raw_items{where}
        ORDER BY created_at, raw_id
        """,
        tuple(params),
    ).fetchall()
    return [_raw_item_from_row(row) for row in rows]


def count_raw_items(
    connection: Connection,
    *,
    supplier_id: str | None = None,
    supplier_variant_id: str | None = None,
    content_type: str | None = None,
) -> int:
    """Count raw items matching the optional filters."""
    conditions: list[str] = []
    params: list[object] = []
    if supplier_id is not None:
        conditions.append("supplier_id = ?")
        params.append(supplier_id)
    if supplier_variant_id is not None:
        conditions.append("variant_id = ?")
        params.append(supplier_variant_id)
    if content_type is not None:
        conditions.append("content_type = ?")
        params.append(content_type)
    where = "" if not conditions else f" WHERE {' AND '.join(conditions)}"
    row = connection.execute(
        f"SELECT COUNT(*) FROM raw_items{where}",
        tuple(params),
    ).fetchone()
    return 0 if row is None else int(row[0])


def get_claim(
    connection: Connection,
    *,
    profile_id: str,
    variant_id: str,
    item_key: str,
) -> RawClaim | None:
    """Return the claim binding of one profile/variant/item, if any."""
    row = connection.execute(
        f"""
        SELECT {_CLAIM_COLUMNS} FROM raw_claims
        WHERE profile_id = ? AND variant_id = ? AND item_key = ?
        """,
        (profile_id, variant_id, item_key),
    ).fetchone()
    return None if row is None else _claim_from_row(row)


def count_claims(connection: Connection, raw_id: str) -> int:
    """Return how many profile/variant bindings reference a raw item."""
    row = connection.execute(
        "SELECT COUNT(*) FROM raw_claims WHERE raw_id = ?",
        (raw_id,),
    ).fetchone()
    return 0 if row is None else int(row[0])


def get_claim_binding(
    connection: Connection,
    *,
    profile_id: str,
    variant_id: str,
    item_key: str,
) -> RawClaimBinding | None:
    """Return the joined raw item and claim for an existing binding."""
    row = connection.execute(
        f"""
        {_BINDING_SELECT}
        WHERE c.profile_id = ? AND c.variant_id = ? AND c.item_key = ?
        """,
        (profile_id, variant_id, item_key),
    ).fetchone()
    return None if row is None else _binding_from_row(row)


def claim_raw_item(
    connection: Connection,
    *,
    supplier_id: str,
    content_type: str,
    supplier_variant_id: str | None = None,
    profile_id: str,
    variant_id: str,
    item_key: str,
    now: datetime,
) -> RawClaimBinding | None:
    """Atomically bind the oldest unclaimed raw item to a profile item.

    Returns the existing binding when ``(profile_id, variant_id, item_key)``
    already claimed a raw item, otherwise selects the oldest raw item of the
    supplier/type/variant not yet claimed by that profile variant and claims
    it with the next ``claim_index`` for that raw item. Returns ``None`` when
    the pool has no eligible item.
    """
    connection.begin()
    existing = get_claim_binding(
        connection,
        profile_id=profile_id,
        variant_id=variant_id,
        item_key=item_key,
    )
    if existing is not None:
        return existing
    while True:
        conditions = [
            "r.supplier_id = ?",
            "r.content_type = ?",
        ]
        params: list[object] = [supplier_id, content_type]
        if supplier_variant_id is not None:
            conditions.append("r.variant_id = ?")
            params.append(supplier_variant_id)
        params.extend([profile_id, variant_id])
        row = connection.execute(
            f"""
            SELECT {", ".join(f"r.{col.strip()}" for col in _RAW_COLUMNS.split(","))}
            FROM raw_items r
            WHERE {" AND ".join(conditions)}
              AND NOT EXISTS (
                  SELECT 1 FROM raw_claims c
                  WHERE c.raw_id = r.raw_id
                    AND c.profile_id = ? AND c.variant_id = ?
              )
            ORDER BY r.created_at, r.raw_id
            LIMIT 1
            """,
            tuple(params),
        ).fetchone()
        if row is None:
            return None
        raw = _raw_item_from_row(row)
        claim_index = count_claims(connection, raw.raw_id) + 1
        moment = _iso(now)
        cursor = connection.execute(
            """
            INSERT INTO raw_claims
                (raw_id, profile_id, variant_id, item_key, claim_index, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(raw_id, profile_id, variant_id) DO NOTHING
            """,
            (
                raw.raw_id,
                profile_id,
                variant_id,
                item_key,
                claim_index,
                moment,
            ),
        )
        if cursor.rowcount == 1:
            return RawClaimBinding(
                raw_id=raw.raw_id,
                supplier_id=raw.supplier_id,
                variant_id=raw.variant_id,
                content_type=raw.content_type,
                path=raw.path,
                meta=raw.meta,
                created_at=raw.created_at,
                profile_id=profile_id,
                item_key=item_key,
                claim_index=claim_index,
            )
        # A parallel item won the race for this raw_id/profile variant or the
        # same item key: check for our own binding first, then retry.
        existing = get_claim_binding(
            connection,
            profile_id=profile_id,
            variant_id=variant_id,
            item_key=item_key,
        )
        if existing is not None:
            return existing
