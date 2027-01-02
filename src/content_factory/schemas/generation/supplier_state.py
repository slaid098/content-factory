"""Pause mode, goal and counters of one generation supplier."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class SupplierMode(StrEnum):
    """Whether automatic generation may top the supplier up on its own."""

    PAUSED = "paused"
    ACTIVE = "active"


@dataclass(frozen=True, slots=True)
class SupplierState:
    """Pause mode, goal, threshold and failure counters of one supplier."""

    supplier_id: str
    mode: str
    target: int
    threshold: int
    pause_reason: str | None
    last_error: str | None
    rent_fail_streak: int
    updated_at: str
