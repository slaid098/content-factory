"""Generation manager: server need, top-up size and rental cost."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from content_factory.schemas.generation.server import GenServer
from content_factory.services.generation.manager import server_costs, servers_needed, top_up_count

_NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)


def _server(**overrides: object) -> GenServer:
    """Return one rented server with fixed prices."""
    values: dict[str, object] = {
        "id": "srv-1",
        "contract_id": "42",
        "gpu": "RTX 5090",
        "status": "active",
        "price_per_hour": 0.5,
        "inet_up_cost": 0.002,
        "inet_down_cost": 0.001,
        "ip": "1.2.3.4",
        "port": 8188,
        "ssh_key": None,
        "rented_at": "2027-01-02T10:00:00+00:00",
        "active_at": "2027-01-02T10:05:00+00:00",
        "last_health_at": "2027-01-02T11:59:00+00:00",
        "to_kill_at": None,
        "killed_at": None,
        "kill_reason": None,
        "items_assigned": 50,
        "items_downloaded": 50,
        "bytes": 1_000_000_000,
        "cost_server_usd": 0.0,
        "cost_inet_usd": 0.0,
        "inet_gb": 0.0,
    }
    values.update(overrides)
    return GenServer(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("queued", "items", "maximum", "expected"),
    [
        (0, 50, 1, 0),
        (1, 50, 1, 1),
        (50, 50, 1, 1),
        (60, 50, 1, 1),
        (60, 50, 2, 2),
        (101, 50, 2, 2),
        (150, 50, 3, 3),
        (1, 0, 1, 0),
        (1, 50, 0, 0),
    ],
)
def test_servers_needed_respects_items_and_max_servers(
    queued: int,
    items: int,
    maximum: int,
    expected: int,
) -> None:
    assert servers_needed(queued, items, maximum) == expected


def test_top_up_starts_only_below_threshold() -> None:
    assert top_up_count(target=10, threshold=3, available=2, pending=1) == 7
    assert top_up_count(target=10, threshold=3, available=3, pending=0) == 0
    assert top_up_count(target=10, threshold=3, available=4, pending=0) == 0


def test_top_up_never_orders_below_zero_or_for_an_invalid_goal() -> None:
    assert top_up_count(target=2, threshold=1, available=0, pending=5) == 0
    assert top_up_count(target=0, threshold=0, available=0, pending=0) == 0
    assert top_up_count(target=1, threshold=2, available=0, pending=0) == 0
    assert top_up_count(target=5, threshold=0, available=0, pending=0) == 0


def test_server_costs_count_hours_and_uploaded_gigabytes() -> None:
    server = _server()

    cost_server, cost_inet, inet_gb = server_costs(server, _NOW)

    assert cost_server == pytest.approx(1.0)
    assert inet_gb == pytest.approx(1.0)
    assert cost_inet == pytest.approx(0.002)


def test_server_costs_never_go_negative_before_rent() -> None:
    server = _server(rented_at="2027-01-02T13:00:00+00:00", bytes=0)

    cost_server, cost_inet, inet_gb = server_costs(server, _NOW)

    assert cost_server == 0.0
    assert cost_inet == 0.0
    assert inet_gb == 0.0
