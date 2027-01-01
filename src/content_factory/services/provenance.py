"""Provenance of a profile asset, chained from its generation key to asset_id.

Publication writes one row per final stock asset. The chain is
``generation key -> raw_id -> asset_id``: the generation key identifies the
planned video, ``raw_id`` the checked supplier file, and ``asset_id`` the
logical identity of the delivered asset. The common fields and any
profile-specific extension keys live in one JSON payload; no JSON sidecar is
written next to the stock media.

The module is driver-agnostic: statements use the shared ``?`` placeholders and
leave the commit to the caller, so provenance is stored in the same
transaction as the stock row and manifest of the publication.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from loguru import logger

from content_factory.schemas.database.port import Connection

PROVENANCE_RETENTION_DAYS = 180

_COLUMNS = "asset_id, raw_id, generation_key, supplier_id, variant_id, payload, created_at"

_SELECT = f"SELECT {_COLUMNS} FROM asset_provenance WHERE asset_id = ?"

_UPSERT = f"""
INSERT INTO asset_provenance ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(asset_id) DO UPDATE SET
    raw_id = COALESCE(excluded.raw_id, asset_provenance.raw_id),
    generation_key = COALESCE(excluded.generation_key, asset_provenance.generation_key),
    supplier_id = COALESCE(excluded.supplier_id, asset_provenance.supplier_id),
    variant_id = COALESCE(excluded.variant_id, asset_provenance.variant_id),
    payload = excluded.payload
"""

_RAW = "SELECT supplier_id, variant_id, meta FROM raw_items WHERE raw_id = ?"

_VIDEO = """
SELECT key, order_id, supplier_id, variant_id, prompt_key, seed, length_frames,
       attempts, prompt_id, server_id, submitted_at, generation_started_at,
       generation_finished_at, downloaded_at, checked_at, size_bytes, download_ms
FROM gen_videos
WHERE {condition}
"""

_SERVER = """
SELECT id, contract_id, gpu, price_per_hour, ip, port, rented_at, active_at,
       killed_at, kill_reason
FROM gen_servers
WHERE id = ?
"""

_PURGE = "DELETE FROM asset_provenance WHERE created_at < ?"


@dataclass(frozen=True, slots=True)
class AssetProvenance:
    """One stored provenance row of a final profile asset."""

    asset_id: str
    raw_id: str | None
    generation_key: str | None
    supplier_id: str | None
    variant_id: str | None
    payload: dict[str, Any]
    created_at: str


def record_provenance(
    connection: Connection,
    *,
    asset_id: str,
    raw_id: str | None = None,
    generation_key: str | None = None,
    supplier_id: str | None = None,
    variant_id: str | None = None,
    payload: Mapping[str, Any] | None = None,
    now: datetime,
) -> AssetProvenance:
    """Store the provenance of one published asset and return the stored row.

    The chain is completed from the generation tables when ``raw_id`` or
    ``generation_key`` is known: the raw pool gives the supplier and variant,
    the planned video gives its key, prompt, seed, frame length and times, and
    the rented server gives the GPU and server identity. Explicit arguments
    and payload keys win over the derived values.

    A repeated publication of the same ``asset_id`` updates the row and keeps
    its first ``created_at``, so retention counts from the first publication.

    Args:
        connection: Open connection to the operational database.
        asset_id: Logical identity of the final profile asset.
        raw_id: Raw pool identity of the checked supplier file.
        generation_key: Key of the planned generation video.
        supplier_id: Supplier that produced the source video.
        variant_id: Supplier variant of the source video.
        payload: JSON-serializable provenance fields; unknown keys are kept.
        now: Publication moment stored as ``created_at``.

    Returns:
        The stored provenance row.

    Raises:
        ValueError: ``asset_id`` is empty or the payload is not JSON.
    """
    identifier = _required_text(asset_id, "asset_id")
    moment = now.astimezone(UTC).isoformat()
    raw = _raw_row(connection, raw_id)
    video = _video_row(connection, raw_id=raw_id, generation_key=generation_key)
    server = _server_row(connection, None if video is None else video.get("server_id"))
    data: dict[str, Any] = {}
    if raw is not None:
        data.update(_raw_payload(raw))
        supplier_id = _first_text(supplier_id, raw.get("supplier_id"))
        variant_id = _first_text(variant_id, raw.get("variant_id"))
    if video is not None:
        data.update(_video_payload(video))
        generation_key = _first_text(generation_key, video.get("generation_key"))
        supplier_id = _first_text(supplier_id, video.get("supplier_id"))
        variant_id = _first_text(variant_id, video.get("variant_id"))
    if server is not None:
        data.update(_server_payload(server))
    data.update(
        _defined_payload(
            {
                "raw_id": raw_id,
                "generation_key": generation_key,
                "supplier_id": supplier_id,
                "variant_id": variant_id,
            }
        )
    )
    if payload is not None:
        data.update(dict(payload))
    connection.execute(
        _UPSERT,
        (
            identifier,
            _optional_text(raw_id),
            _optional_text(generation_key),
            _optional_text(supplier_id),
            _optional_text(variant_id),
            _dump_payload(data),
            moment,
        ),
    )
    stored = get_provenance(connection, identifier)
    if stored is None:  # pragma: no cover - guarded by the upsert above
        raise RuntimeError(f"провенанс {identifier!r} не найден после записи")
    return stored


def get_provenance(connection: Connection, asset_id: str) -> AssetProvenance | None:
    """Return the provenance of one asset or ``None`` when it was not stored."""
    row = connection.execute(_SELECT, (_required_text(asset_id, "asset_id"),)).fetchone()
    return None if row is None else _from_row(row)


def purge_provenance(
    connection: Connection,
    *,
    now: datetime,
    days: int = PROVENANCE_RETENTION_DAYS,
) -> int:
    """Delete provenance rows older than the retention window.

    Args:
        connection: Open connection to the operational database.
        now: Moment that starts the retention window.
        days: Retention length; defaults to 180 days.

    Returns:
        Number of removed rows.

    Raises:
        ValueError: ``days`` is not positive.
    """
    if days <= 0:
        raise ValueError("срок хранения провенанса должен быть больше нуля")
    cutoff = (now.astimezone(UTC) - timedelta(days=days)).isoformat()
    return int(connection.execute(_PURGE, (cutoff,)).rowcount)


def _required_text(value: object, field: str) -> str:
    """Return a non-empty stripped string or raise ``ValueError``."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"поле {field} провенанса должно быть непустой строкой")
    return value.strip()


def _optional_text(value: object) -> str | None:
    """Return a stripped non-empty string or ``None``."""
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _first_text(*values: object) -> str | None:
    """Return the first non-empty text value."""
    for value in values:
        text = _optional_text(value)
        if text is not None:
            return text
    return None


def _dump_payload(payload: Mapping[str, Any]) -> str:
    """Serialize provenance fields as canonical JSON text."""
    try:
        return json.dumps(
            dict(payload),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as ex:
        raise ValueError(f"payload провенанса не сериализуется в JSON: {ex}") from ex


def _load_payload(raw: object) -> dict[str, Any]:
    """Parse a stored payload defensively."""
    try:
        value = json.loads(raw) if isinstance(raw, str) and raw else {}
    except json.JSONDecodeError:
        logger.bind(asset_provenance=True).warning("payload провенанса повреждён")
        return {}
    return value if isinstance(value, dict) else {}


def _from_row(row: Any) -> AssetProvenance:
    """Build one provenance record from a selected row."""
    return AssetProvenance(
        asset_id=str(row[0]),
        raw_id=_optional_text(row[1]),
        generation_key=_optional_text(row[2]),
        supplier_id=_optional_text(row[3]),
        variant_id=_optional_text(row[4]),
        payload=_load_payload(row[5]),
        created_at=str(row[6]),
    )


def _raw_row(connection: Connection, raw_id: str | None) -> dict[str, Any] | None:
    """Return the raw pool row of *raw_id* in any pool table state."""
    identifier = _optional_text(raw_id)
    if identifier is None:
        return None
    row = connection.execute(_RAW, (identifier,)).fetchone()
    if row is None:
        return None
    return {
        "supplier_id": row[0],
        "variant_id": row[1],
        "meta": _load_payload(row[2]),
    }


def _video_row(
    connection: Connection,
    *,
    raw_id: str | None,
    generation_key: str | None,
) -> dict[str, Any] | None:
    """Return the planned generation video of a key or raw item."""
    key = _optional_text(generation_key)
    if key is not None:
        row = connection.execute(_VIDEO.format(condition="key = ?"), (key,)).fetchone()
        return None if row is None else _mapped_video(row)
    identifier = _optional_text(raw_id)
    if identifier is None:
        return None
    row = connection.execute(
        _VIDEO.format(condition="raw_id = ? ORDER BY created_at, key LIMIT 1"),
        (identifier,),
    ).fetchone()
    return None if row is None else _mapped_video(row)


def _mapped_video(row: Any) -> dict[str, Any]:
    """Return the selected video columns with their payload names."""
    return {
        "generation_key": row[0],
        "order_id": row[1],
        "supplier_id": row[2],
        "variant_id": row[3],
        "prompt_key": row[4],
        "seed": row[5],
        "length_frames": row[6],
        "generation_attempts": row[7],
        "prompt_id": row[8],
        "server_id": row[9],
        "submitted_at": row[10],
        "generation_started_at": row[11],
        "generation_finished_at": row[12],
        "downloaded_at": row[13],
        "checked_at": row[14],
        "size_bytes": row[15],
        "download_ms": row[16],
    }


def _server_row(connection: Connection, server_id: object) -> dict[str, Any] | None:
    """Return the rented server row of a generation video."""
    identifier = _optional_text(server_id)
    if identifier is None:
        return None
    row = connection.execute(_SERVER, (identifier,)).fetchone()
    if row is None:
        return None
    return {
        "server_id": row[0],
        "server_contract_id": row[1],
        "gpu": row[2],
        "server_price_per_hour": row[3],
        "server_ip": row[4],
        "server_port": row[5],
        "server_rented_at": row[6],
        "server_active_at": row[7],
        "server_killed_at": row[8],
        "server_kill_reason": row[9],
    }


def _raw_payload(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Return the raw item metadata as provenance fields."""
    meta = raw.get("meta")
    return dict(meta) if isinstance(meta, Mapping) else {}


def _video_payload(video: Mapping[str, Any]) -> dict[str, Any]:
    """Return defined generation fields without ``None`` values."""
    return _defined_payload(video)


def _server_payload(server: Mapping[str, Any]) -> dict[str, Any]:
    """Return defined server fields without ``None`` values."""
    return _defined_payload(server)


def _defined_payload(values: Mapping[str, Any]) -> dict[str, Any]:
    """Return a payload copy without ``None`` values."""
    return {str(key): value for key, value in values.items() if value is not None}


__all__ = [
    "PROVENANCE_RETENTION_DAYS",
    "AssetProvenance",
    "get_provenance",
    "purge_provenance",
    "record_provenance",
]
