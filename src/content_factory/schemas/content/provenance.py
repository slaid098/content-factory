"""Stored provenance of one final profile asset."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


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


__all__ = ["AssetProvenance"]
