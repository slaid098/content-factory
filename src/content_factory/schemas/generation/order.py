"""One supplier run of planned videos."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class GenOrder:
    """One supplier run of N planned videos."""

    id: str
    supplier_id: str
    requested: int
    status: str
    source: str
    stop_reason: str | None
    created_at: str
    stopped_at: str | None
