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


def _parse_meta(meta_text: Any) -> dict[str, Any]:
    """Parse stored metadata JSON defensively."""
    meta = json.loads(meta_text) if meta_text else {}
    return meta if isinstance(meta, dict) else {}


def _raw_item_from_row(row: Any) -> RawItem:
    """Build a RawItem from a database row."""
    return RawItem(
        raw_id=str(row[0]),
        supplier_id=str(row[1]),
        variant_id=str(row[2]),
        content_type=str(row[3]),
        path=str(row[4]),
        meta=_parse_meta(row[5]),
        created_at=str(row[6]),
    )


_RAW_COLUMNS = "raw_id, supplier_id, variant_id, content_type, path, meta, created_at"
_BINDING_SELECT = """
    SELECT r.raw_id, r.supplier_id, r.variant_id, r.content_type, r.path,
           r.meta, r.created_at, c.profile_id, c.item_key, c.claim_index
    FROM raw_claims c
    JOIN raw_items r ON r.raw_id = c.raw_id
"""


def _binding_from_row(row: Any) -> RawClaimBinding:
    """Build a binding from a joined raw item and claim row."""
    return RawClaimBinding(
        raw_id=str(row[0]),
        supplier_id=str(row[1]),
        variant_id=str(row[2]),
        content_type=str(row[3]),
        path=str(row[4]),
        meta=_parse_meta(row[5]),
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


def count_claims(connection: Connection, raw_id: str) -> int:
    """Return how many profile/variant bindings reference a raw item."""
    row = connection.execute(
        "SELECT COUNT(*) FROM raw_claims WHERE raw_id = ?",
        (raw_id,),
    ).fetchone()
    return 0 if row is None else int(row[0])


def count_unclaimed_raw_items(
    connection: Connection,
    *,
    supplier_id: str,
    content_type: str,
) -> int:
    """Return supplier files of one type that no profile has claimed yet.

    An item with at least one claim is already on its way to a profile, so the
    supplier stock top-up must not count it as free.
    """
    row = connection.execute(
        """
        SELECT COUNT(*)
        FROM raw_items AS r
        WHERE r.supplier_id = ? AND r.content_type = ?
          AND NOT EXISTS (SELECT 1 FROM raw_claims AS c WHERE c.raw_id = r.raw_id)
        """,
        (supplier_id, content_type),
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


def _select_raw_item(
    connection: Connection,
    *,
    supplier_id: str,
    content_type: str,
    supplier_variant_id: str | None,
    profile_id: str,
    variant_id: str,
) -> RawItem | None:
    """Select the oldest raw item not yet bound to this profile variant."""
    conditions = ["r.supplier_id = ?", "r.content_type = ?"]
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
    return None if row is None else _raw_item_from_row(row)


def _insert_claim(
    connection: Connection,
    *,
    raw_id: str,
    profile_id: str,
    variant_id: str,
    item_key: str,
    now: datetime,
) -> bool:
    """Insert a claim with the next claim_index, or do nothing on conflict."""
    cursor = connection.execute(
        """
        INSERT INTO raw_claims
            (raw_id, profile_id, variant_id, item_key, claim_index, created_at)
        SELECT ?, ?, ?, ?, COALESCE(MAX(claim_index), 0) + 1, ?
        FROM raw_claims
        WHERE raw_id = ?
        ON CONFLICT DO NOTHING
        """,
        (raw_id, profile_id, variant_id, item_key, _iso(now), raw_id),
    )
    return cursor.rowcount == 1


def _claim_index(
    connection: Connection,
    *,
    raw_id: str,
    profile_id: str,
    variant_id: str,
    item_key: str,
) -> int:
    """Return the stored claim_index of a just-inserted binding."""
    row = connection.execute(
        """
        SELECT claim_index FROM raw_claims
        WHERE profile_id = ? AND variant_id = ? AND item_key = ?
        """,
        (profile_id, variant_id, item_key),
    ).fetchone()
    if row is None:
        row = connection.execute(
            """
            SELECT claim_index FROM raw_claims
            WHERE raw_id = ? AND profile_id = ? AND variant_id = ?
            """,
            (raw_id, profile_id, variant_id),
        ).fetchone()
    if row is None:
        raise RuntimeError("claim binding is missing after insert")
    return int(row[0])


def _binding_for(
    raw: RawItem,
    *,
    profile_id: str,
    item_key: str,
    claim_index: int,
) -> RawClaimBinding:
    """Assemble a claim binding for a selected raw item."""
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


def _claim_loop(
    connection: Connection,
    *,
    supplier_id: str,
    content_type: str,
    supplier_variant_id: str | None,
    profile_id: str,
    variant_id: str,
    item_key: str,
    now: datetime,
) -> RawClaimBinding | None:
    """Retry selection until a claim is inserted or the pool is exhausted."""
    while True:
        raw = _select_raw_item(
            connection,
            supplier_id=supplier_id,
            content_type=content_type,
            supplier_variant_id=supplier_variant_id,
            profile_id=profile_id,
            variant_id=variant_id,
        )
        if raw is None:
            return None
        inserted = _insert_claim(
            connection,
            raw_id=raw.raw_id,
            profile_id=profile_id,
            variant_id=variant_id,
            item_key=item_key,
            now=now,
        )
        if inserted:
            index = _claim_index(
                connection,
                raw_id=raw.raw_id,
                profile_id=profile_id,
                variant_id=variant_id,
                item_key=item_key,
            )
            return _binding_for(
                raw,
                profile_id=profile_id,
                item_key=item_key,
                claim_index=index,
            )
        existing = get_claim_binding(
            connection,
            profile_id=profile_id,
            variant_id=variant_id,
            item_key=item_key,
        )
        if existing is not None:
            return existing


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
    return _claim_loop(
        connection,
        supplier_id=supplier_id,
        content_type=content_type,
        supplier_variant_id=supplier_variant_id,
        profile_id=profile_id,
        variant_id=variant_id,
        item_key=item_key,
        now=now,
    )
