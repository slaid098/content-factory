"""Persisted state of the supplier session gate."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class SupplierSession:
    """Gate row of one supplier profile.

    ``next_session_at`` is the earliest moment the next session may start.
    ``claimed_at`` is set while a session runs and cleared when it finishes.
    """

    profile_id: str
    next_session_at: datetime | None
    claimed_at: datetime | None
    updated_at: datetime
