"""One rented generation server with its status and metrics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class RentedServer:
    """One rented Vast.ai server: contract, prices, address and rent time."""

    contract_id: str
    gpu: str
    price_per_hour: float
    inet_up_cost: float
    inet_down_cost: float
    ip: str | None
    port: int | None
    ssh_key: str
    rented_at: datetime


@dataclass(frozen=True, slots=True)
class GenServer:
    """One rented Vast.ai server with its status and metrics."""

    id: str
    contract_id: str | None
    gpu: str
    status: str
    price_per_hour: float
    inet_up_cost: float
    inet_down_cost: float
    ip: str | None
    port: int | None
    ssh_key: str | None
    rented_at: str
    active_at: str | None
    last_health_at: str | None
    to_kill_at: str | None
    killed_at: str | None
    kill_reason: str | None
    items_assigned: int
    items_downloaded: int
    bytes: int
    cost_server_usd: float
    cost_inet_usd: float
    inet_gb: float
