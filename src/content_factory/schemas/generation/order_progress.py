"""Downloaded count, active server and last error of one order."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class OrderProgress:
    """Downloaded count, active server and last error of one order."""

    order_id: str
    supplier_id: str
    requested: int
    downloaded: int
    status: str
    active_server_id: str | None
    last_error: str | None
