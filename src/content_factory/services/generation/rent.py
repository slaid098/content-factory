"""Rental and teardown of one Vast.ai server scored by full cost.

The manager flow rents the offer with the lowest full cost among those that
pass every filter of the supplier: the hourly server price plus the estimated
download and upload traffic of one server batch. The cold start and the image
pull stay out of the formula: the bill shows them through ``rented_at`` and
``active_at``, so rental does not guess them. No fitting offer is an error for
the caller; rental never raises the ceilings of the supplier.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import Any

from loguru import logger

from content_factory.exceptions.generator import RentError
from content_factory.schemas.generation.server import RentedServer
from content_factory.schemas.generation.supplier_data import SupplierServer
from content_factory.schemas.generator.server import RentOptions
from content_factory.services.generator import (
    GENERATOR_LABEL,
    VastProvider,
    connection_from_instance,
    destroy_verified,
)

RELIABILITY_MIN = 0.80
CUDA_MIN = 12.6
OFFER_LIMIT = 20

_ONSTART_CMD = "bash /start.sh"
_ENV = {"OPEN_BUTTON_TOKEN": "comfy"}
_DEFAULTS = RentOptions()


def offer_query(server: SupplierServer) -> dict[str, Any]:
    """Build the Vast.ai offer query of one supplier inside its ceilings."""
    return {
        "limit": OFFER_LIMIT,
        "order": [["dph_total", "asc"]],
        "type": "bid",
        "rentable": {"eq": True},
        "num_gpus": {"eq": 1},
        "gpu_name": {"in": list(server.gpus)},
        "gpu_ram": {"gte": _DEFAULTS.gpu_ram},
        "disk_space": {"gte": _DEFAULTS.disk_space},
        "inet_down": {"gte": server.inet_down},
        "inet_up_cost": {"lte": server.max_inet_cost_per_gb},
        "inet_down_cost": {"lte": server.max_inet_cost_per_gb},
        "dph_total": {"lte": server.max_cost_per_hour},
        "reliability2": {"gte": RELIABILITY_MIN},
        "cuda_max_good": {"gte": CUDA_MIN},
    }


def total_cost(
    offer: Mapping[str, Any],
    server: SupplierServer,
    items_per_server: int,
) -> float:
    """Return the full cost of one offer: server rent plus both traffic flows.

    The formula is ``dph_total × items_per_server × avg_video_min / 60``
    plus the download of the image and the upload of every video. The cold
    start and the server rise are excluded.
    """
    hours = items_per_server * server.avg_video_min / 60
    return (
        _cost(offer.get("dph_total")) * hours
        + _cost(offer.get("inet_down_cost")) * server.image_gb
        + _cost(offer.get("inet_up_cost")) * server.video_gb * items_per_server
    )


def offer_fits(offer: Mapping[str, Any], server: SupplierServer) -> bool:
    """Return whether one offer passes every filter and price ceiling."""
    return (
        _offer_id(offer.get("id")) != ""
        and _text(offer.get("gpu_name")) in server.gpus
        and _cost(offer.get("dph_total")) <= server.max_cost_per_hour
        and _cost(offer.get("inet_down_cost")) <= server.max_inet_cost_per_gb
        and _cost(offer.get("inet_up_cost")) <= server.max_inet_cost_per_gb
        and _at_least(offer.get("inet_down"), server.inet_down)
        and _at_least(offer.get("reliability2"), RELIABILITY_MIN)
        and _at_least(offer.get("cuda_max_good"), CUDA_MIN)
        and _at_least(offer.get("gpu_ram"), _DEFAULTS.gpu_ram)
        and _at_least(offer.get("disk_space"), _DEFAULTS.disk_space)
    )


def choose_offer(
    offers: Iterable[Mapping[str, Any]],
    server: SupplierServer,
    items_per_server: int,
) -> Mapping[str, Any] | None:
    """Return the fitting offer with the lowest full cost, or ``None``."""
    fitting = [offer for offer in offers if offer_fits(offer, server)]
    if not fitting:
        return None
    return min(fitting, key=lambda offer: total_cost(offer, server, items_per_server))


def rent_server(
    provider: VastProvider,
    server: SupplierServer,
    *,
    items_per_server: int,
    ssh_key: str,
    now: datetime,
) -> RentedServer:
    """Rent one GPU from the cheapest fitting offer and return its contract.

    Args:
        provider: Vast.ai CLI client.
        server: Validated server block of a supplier with its ceilings.
        items_per_server: Batch size used by the cost estimate.
        ssh_key: Public SSH key stored in the server row, empty when unused.
        now: Rent moment stored in the server row.

    Returns:
        The contract with its GPU, prices, public address and rent time. The
        port stays ``None`` until the status flow sees the ComfyUI container.

    Raises:
        RentError: No offer fits the ceilings, or Vast.ai refused the search or
            the rental. The caller counts the failure and keeps the ceilings.
    """
    offer = choose_offer(provider.search_offers(offer_query(server)), server, items_per_server)
    if offer is None:
        raise RentError(_no_offers(server))
    contract_id = provider.create_instance(_create_config(offer, server, ssh_key))
    ip, port = _address(provider, contract_id, offer)
    return RentedServer(
        contract_id=contract_id,
        gpu=_text(offer.get("gpu_name")),
        price_per_hour=_cost(offer.get("dph_total")),
        inet_up_cost=_cost(offer.get("inet_up_cost")),
        inet_down_cost=_cost(offer.get("inet_down_cost")),
        ip=ip,
        port=port,
        ssh_key=ssh_key,
        rented_at=now,
    )


def destroy_server(
    provider: VastProvider,
    contract_id: str,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Destroy one rented contract and prove it left the account list.

    Raises:
        RentError: The instance is still listed after every attempt.
    """
    return destroy_verified(provider, contract_id, sleep=sleep)


def _no_offers(server: SupplierServer) -> str:
    """Return the operator-facing reason of a rental without offers."""
    return (
        f"нет офферов: сервер ≤ ${server.max_cost_per_hour:g}/ч, "
        f"интернет ≤ ${server.max_inet_cost_per_gb:g}/ГБ; подними потолок или жди"
    )


def _create_config(
    offer: Mapping[str, Any],
    server: SupplierServer,
    ssh_key: str,
) -> dict[str, Any]:
    """Build the Vast.ai create-instance payload of the chosen offer."""
    env = dict(_ENV)
    if ssh_key.strip():
        env["SSH_PUBLIC_KEY"] = ssh_key.strip()
    return {
        "offer_id": _offer_id(offer.get("id")),
        "image": server.image,
        "disk": _DEFAULTS.disk_space,
        "env": env,
        "label": GENERATOR_LABEL,
        "onstart_cmd": _ONSTART_CMD,
    }


def _address(
    provider: VastProvider,
    contract_id: str,
    offer: Mapping[str, Any],
) -> tuple[str | None, int | None]:
    """Read the public address now; the status flow fills a missing port later."""
    try:
        instance = provider.show_instance(contract_id)
    except RentError as ex:
        logger.bind(contract_id=contract_id, error=str(ex), error_type=type(ex).__name__).warning(
            f"Адрес арендованного {contract_id} пока неизвестен: {ex}"
        )
    else:
        connection = connection_from_instance(contract_id, instance)
        if connection is not None:
            return connection.ip, connection.port
    return _text(offer.get("public_ipaddr")) or None, None


def _at_least(value: object, minimum: float) -> bool:
    """Return whether a present finite number reaches *minimum*."""
    number = _cost(value)
    return math.isfinite(number) and number >= minimum


def _cost(value: object) -> float:
    """Return a non-negative number, or infinity for a missing or broken one."""
    try:
        number = float(str(value))
    except (TypeError, ValueError):
        return math.inf
    return number if math.isfinite(number) and number >= 0 else math.inf


def _offer_id(value: object) -> str:
    """Return the offer id as text; the Vast CLI prints it as a number."""
    return str(value or "").strip()


def _text(value: object) -> str:
    """Return a stripped string value or an empty string."""
    return value.strip() if isinstance(value, str) else ""


__all__ = [
    "CUDA_MIN",
    "OFFER_LIMIT",
    "RELIABILITY_MIN",
    "choose_offer",
    "destroy_server",
    "offer_fits",
    "offer_query",
    "rent_server",
    "total_cost",
]
