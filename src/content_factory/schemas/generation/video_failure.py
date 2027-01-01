"""Result of a failed video attempt and its effect on the order."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class VideoFailure:
    """Result of a failed video attempt and its effect on the order."""

    key: str
    order_id: str
    attempts: int
    failed: bool
    pause_supplier: bool
