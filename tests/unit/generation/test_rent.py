"""Rental of a Vast.ai server: full-cost formula, filters, ceilings and teardown."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from content_factory.exceptions.generator import RentError
from content_factory.schemas.generation.supplier_data import SupplierServer
from content_factory.services.generation.rent import (
    choose_offer,
    destroy_server,
    offer_fits,
    offer_query,
    rent_server,
    total_cost,
)
from content_factory.services.generator import GENERATOR_LABEL

_NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
_ITEMS = 50
_PORT = {"8188/tcp": [{"HostPort": "40123"}]}


def _server(**overrides: Any) -> SupplierServer:
    """Return the agreed h3_video server block with optional overrides."""
    values: dict[str, Any] = {
        "gpus": ("RTX 5090",),
        "image": "img",
        "max_cost_per_hour": 1.0,
        "max_inet_cost_per_gb": 0.004,
        "inet_down": 500,
        "server_ready_timeout": 3600,
        "comfy_health_timeout": 300,
        "cold_start_timeout": 900,
        "video_timeout": 600,
        "image_gb": 8.0,
        "video_gb": 0.005,
        "avg_video_min": 5.0,
    }
    values.update(overrides)
    return SupplierServer(**values)


def _offer(**overrides: Any) -> dict[str, Any]:
    """Return one Vast.ai offer that passes every default filter."""
    values: dict[str, Any] = {
        "id": "1",
        "gpu_name": "RTX 5090",
        "dph_total": 0.6,
        "inet_down_cost": 0.001,
        "inet_up_cost": 0.002,
        "inet_down": 1000,
        "reliability2": 0.99,
        "cuda_max_good": 12.8,
        "gpu_ram": 64,
        "disk_space": 100,
        "public_ipaddr": "1.2.3.4",
    }
    values.update(overrides)
    return values


class _Provider:
    """In-memory Vast.ai account with recorded queries and rentals."""

    def __init__(
        self,
        offers: list[dict[str, Any]] | None = None,
        *,
        search_error: RentError | None = None,
        create_error: RentError | None = None,
        instance: dict[str, Any] | None = None,
    ) -> None:
        self.offers = list(offers or [])
        self.search_error = search_error
        self.create_error = create_error
        self.instance = instance
        self.queries: list[Mapping[str, Any]] = []
        self.created: list[Mapping[str, Any]] = []
        self.destroyed: list[str] = []
        self.instances: dict[str, dict[str, Any]] = {}
        self.stay_listed = False

    def search_offers(self, query: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        if self.search_error is not None:
            raise self.search_error
        self.queries.append(dict(query or {}))
        return self.offers

    def create_instance(self, config: Mapping[str, Any]) -> str:
        if self.create_error is not None:
            raise self.create_error
        self.created.append(dict(config))
        contract_id = "c-1"
        self.instances[contract_id] = dict(self.instance or {})
        return contract_id

    def show_instance(self, contract_id: str) -> dict[str, Any]:
        instance = self.instances.get(contract_id)
        if instance is None:
            raise RentError(f"Instance {contract_id} not found")
        return instance

    def destroy_instance(self, contract_id: str) -> bool:
        self.destroyed.append(contract_id)
        if not self.stay_listed:
            self.instances.pop(contract_id, None)
        return True


def test_total_cost_counts_server_and_both_traffic_flows() -> None:
    offer = _offer(dph_total=0.6, inet_down_cost=0.001, inet_up_cost=0.002)

    total = total_cost(offer, _server(), _ITEMS)

    server = 0.6 * (_ITEMS * 5.0 / 60)
    down = 0.001 * 8.0
    up = 0.002 * 0.005 * _ITEMS
    assert total == pytest.approx(server + down + up)
    assert total == pytest.approx(2.5 + 0.008 + 0.0005)


def test_total_cost_uses_supplier_overrides() -> None:
    server = _server(image_gb=100.0, video_gb=0.5, avg_video_min=10.0)
    offer = _offer(dph_total=0.5, inet_down_cost=0.002, inet_up_cost=0.003)

    total = total_cost(offer, server, 10)

    assert total == pytest.approx(0.5 * (10 * 10.0 / 60) + 0.002 * 100 + 0.003 * 0.5 * 10)


def test_query_uses_global_ceilings_filters_and_gpu_list() -> None:
    query = offer_query(_server(gpus=("RTX 5090", "RTX 4090")))

    assert query["dph_total"] == {"lte": 1.0}
    assert query["inet_up_cost"] == {"lte": 0.004}
    assert query["inet_down_cost"] == {"lte": 0.004}
    assert query["inet_down"] == {"gte": 500}
    assert query["gpu_name"] == {"in": ["RTX 5090", "RTX 4090"]}
    assert query["num_gpus"] == {"eq": 1}
    assert query["reliability2"] == {"gte": 0.8}
    assert query["cuda_max_good"] == {"gte": 12.6}
    assert query["gpu_ram"] == {"gte": 30}
    assert query["disk_space"] == {"gte": 80}


def test_supplier_override_lowers_server_ceiling_to_eighty_cents() -> None:
    server = _server(max_cost_per_hour=0.8)

    assert offer_query(server)["dph_total"] == {"lte": 0.8}
    assert choose_offer([_offer(dph_total=0.9)], server, _ITEMS) is None
    assert choose_offer([_offer(dph_total=0.81)], server, _ITEMS) is None
    assert choose_offer([_offer(dph_total=0.8)], server, _ITEMS) is not None


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"gpu_name": "RTX 4090"}, id="foreign-gpu"),
        pytest.param({"gpu_ram": 16}, id="small-ram"),
        pytest.param({"gpu_ram": None}, id="missing-ram"),
        pytest.param({"disk_space": 50}, id="small-disk"),
        pytest.param({"disk_space": None}, id="missing-disk"),
        pytest.param({"inet_down": 499}, id="slow-internet"),
        pytest.param({"inet_down": None}, id="missing-internet-speed"),
        pytest.param({"inet_down": "fast"}, id="broken-internet-speed"),
        pytest.param({"inet_down_cost": 0.005}, id="expensive-download"),
        pytest.param({"inet_down_cost": None}, id="missing-download-price"),
        pytest.param({"inet_up_cost": 0.005}, id="expensive-upload"),
        pytest.param({"inet_up_cost": None}, id="missing-upload-price"),
        pytest.param({"reliability2": 0.79}, id="low-reliability"),
        pytest.param({"reliability2": None}, id="missing-reliability"),
        pytest.param({"cuda_max_good": 12.5}, id="old-cuda"),
        pytest.param({"cuda_max_good": None}, id="missing-cuda"),
        pytest.param({"dph_total": 1.01}, id="price-over-ceiling"),
        pytest.param({"dph_total": None}, id="missing-price"),
        pytest.param({"id": ""}, id="no-id"),
        pytest.param({"id": 0}, id="zero-id"),
    ],
)
def test_offer_fits_rejects_a_broken_offer(overrides: dict[str, Any]) -> None:
    offer = _offer(**overrides)

    assert offer_fits(offer, _server()) is False
    assert choose_offer([offer], _server(), _ITEMS) is None


def test_offer_fits_accepts_an_offer_on_every_ceiling() -> None:
    offer = _offer(
        dph_total=1.0,
        inet_down_cost=0.004,
        inet_up_cost=0.004,
        inet_down=500,
        reliability2=0.8,
        cuda_max_good=12.6,
        gpu_ram=30,
        disk_space=80,
    )

    assert offer_fits(offer, _server()) is True
    assert choose_offer([offer], _server(), _ITEMS) == offer


def test_choose_offer_takes_the_minimal_full_cost() -> None:
    server = _server(image_gb=100.0)
    fast_internet = _offer(id="fast", dph_total=0.6, inet_down_cost=0.0001, inet_up_cost=0.0001)
    cheap_server = _offer(id="cheap", dph_total=0.55, inet_down_cost=0.004, inet_up_cost=0.004)

    chosen = choose_offer([cheap_server, fast_internet], server, _ITEMS)

    assert chosen is not None
    assert chosen["id"] == "fast"
    assert total_cost(fast_internet, server, _ITEMS) < total_cost(cheap_server, server, _ITEMS)


def test_choose_offer_without_offers_returns_none() -> None:
    assert choose_offer([], _server(), _ITEMS) is None


def test_rent_server_returns_contract_prices_and_address() -> None:
    provider = _Provider(
        [_offer(id="7")],
        instance={"public_ipaddr": "1.2.3.4", "ports": _PORT},
    )

    rented = rent_server(
        provider,
        _server(),
        items_per_server=_ITEMS,
        ssh_key="ssh-ed25519 test",
        now=_NOW,
    )

    assert rented.contract_id == "c-1"
    assert rented.gpu == "RTX 5090"
    assert rented.price_per_hour == pytest.approx(0.6)
    assert rented.inet_down_cost == pytest.approx(0.001)
    assert rented.inet_up_cost == pytest.approx(0.002)
    assert rented.ip == "1.2.3.4"
    assert rented.port == 40123
    assert rented.ssh_key == "ssh-ed25519 test"
    assert rented.rented_at == _NOW
    assert provider.created[0]["offer_id"] == "7"
    assert provider.created[0]["image"] == "img"
    assert provider.created[0]["label"] == GENERATOR_LABEL
    assert provider.created[0]["env"] == {
        "OPEN_BUTTON_TOKEN": "comfy",
        "SSH_PUBLIC_KEY": "ssh-ed25519 test",
    }


def test_rent_server_rents_the_cheapest_fitting_offer() -> None:
    provider = _Provider([_offer(id="8", dph_total=0.9), _offer(id="7", dph_total=0.6)])

    rent_server(provider, _server(), items_per_server=_ITEMS, ssh_key="", now=_NOW)

    assert provider.created[0]["offer_id"] == "7"
    assert provider.created[0]["env"] == {"OPEN_BUTTON_TOKEN": "comfy"}
    assert provider.queries[0]["dph_total"] == {"lte": 1.0}


def test_numeric_offer_id_of_the_vast_cli_is_rented() -> None:
    offer = _offer(id=43812)
    provider = _Provider([offer])

    assert offer_fits(offer, _server()) is True
    rent_server(provider, _server(), items_per_server=_ITEMS, ssh_key="", now=_NOW)

    assert provider.created[0]["offer_id"] == "43812"


def test_rent_server_keeps_address_unknown_until_status_flow() -> None:
    provider = _Provider([_offer(public_ipaddr="5.6.7.8")], instance=None)

    rented = rent_server(provider, _server(), items_per_server=_ITEMS, ssh_key="", now=_NOW)

    assert rented.ip == "5.6.7.8"
    assert rented.port is None


def test_rent_server_raises_with_ceilings_when_no_offer_fits() -> None:
    provider = _Provider([_offer(dph_total=1.2)])

    with pytest.raises(RentError, match="нет офферов: сервер ≤ \\$1/ч, интернет ≤ \\$0.004/ГБ"):
        rent_server(provider, _server(), items_per_server=_ITEMS, ssh_key="", now=_NOW)

    assert provider.created == []


def test_rent_server_reports_the_supplier_override_in_the_reason() -> None:
    provider = _Provider([])

    with pytest.raises(RentError, match="сервер ≤ \\$0.8/ч"):
        rent_server(
            provider,
            _server(max_cost_per_hour=0.8),
            items_per_server=_ITEMS,
            ssh_key="",
            now=_NOW,
        )


def test_rent_server_returns_a_vast_search_error() -> None:
    provider = _Provider(search_error=RentError("Vast.ai: invalid api key"))

    with pytest.raises(RentError, match="invalid api key"):
        rent_server(provider, _server(), items_per_server=_ITEMS, ssh_key="", now=_NOW)


def test_rent_server_returns_a_vast_create_error() -> None:
    provider = _Provider([_offer()], create_error=RentError("Vast.ai: no such offer"))

    with pytest.raises(RentError, match="no such offer"):
        rent_server(provider, _server(), items_per_server=_ITEMS, ssh_key="", now=_NOW)


def test_destroy_server_verifies_the_instance_is_gone() -> None:
    provider = _Provider()
    provider.instances["c-1"] = {"id": "c-1"}

    assert destroy_server(provider, "c-1", sleep=lambda _: None) is True
    assert provider.destroyed == ["c-1"]
    assert provider.instances == {}


def test_destroy_server_raises_when_the_instance_stays_listed() -> None:
    provider = _Provider()
    provider.instances["c-1"] = {"id": "c-1"}
    provider.stay_listed = True

    with pytest.raises(RentError, match="не уничтожен"):
        destroy_server(provider, "c-1", sleep=lambda _: None)
