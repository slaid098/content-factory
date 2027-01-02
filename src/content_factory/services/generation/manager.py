"""One manager tick: kill marked servers, top up suppliers and rent a GPU.

The manager is the only flow that spends money. It opens the database, looks
for ``to_kill`` servers, verified raw stock below the threshold of an active
supplier and queued work without a live server. With nothing to do it returns
without opening a Vast.ai client. Kill and rent are separate actions: a failed
teardown leaves the row ``to_kill`` for the next tick and never blocks the
rental of another server.

The failed rent streak is stored per supplier: no offers inside the ceilings, a
Vast.ai error and a server that never came up all count as one kind of failure.
A successful rent resets it; three failures in a row send one ``rent_failed``
alert through :mod:`content_factory.services.notify`, whose cooldown keeps the
next alert an hour away. The manager never raises the ceilings and never sends
a "done" message.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from loguru import logger

from content_factory.config.settings import GeneratorSettings
from content_factory.db import raw_pool
from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.generator import RentError
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.generation.server import GenServer
from content_factory.schemas.generation.supplier_state import SupplierState
from content_factory.schemas.notify.alert import AlertKind
from content_factory.services.generation import store
from content_factory.services.generation.order import plan_order
from content_factory.services.generation.rent import destroy_server, rent_server
from content_factory.services.generation.supplier_data import load_supplier_data
from content_factory.services.generator.vast_cli import VastProvider
from content_factory.services.notify.service import send_alert

RENT_FAIL_ALERT_STREAK = 3
"""Failures in a row that turn the rent loop into one alert."""
_GB = 1_000_000_000
_FLOW = "generation_manager"


@dataclass(frozen=True, slots=True)
class ManagerReport:
    """What one manager tick changed in the database."""

    killed: int = 0
    rented: int = 0
    orders: int = 0
    rent_failures: int = 0
    idle: bool = False

    def code(self) -> str:
        """Return the short outcome code of the tick."""
        return f"killed={self.killed} rented={self.rented} orders={self.orders}"


def servers_needed(queued: int, items_per_server: int, max_servers: int) -> int:
    """Return how many live servers the queued work asks for."""
    if queued <= 0 or items_per_server <= 0 or max_servers <= 0:
        return 0
    return min(max_servers, math.ceil(queued / items_per_server))


def top_up_count(
    *,
    target: int,
    threshold: int,
    available: int,
    pending: int,
) -> int:
    """Return how many videos an active supplier should order now.

    The automatic top-up starts only when verified free raw stock is strictly
    below ``threshold``. The order covers the goal minus the free stock and the
    videos already in progress; an invalid goal or threshold orders nothing.
    """
    if target < 1 or threshold < 0 or threshold > target:
        return 0
    if available >= threshold:
        return 0
    return max(0, target - available - pending)


def server_costs(server: GenServer, now: datetime) -> tuple[float, float, float]:
    """Return the server, internet and traffic costs of one rental.

    The server part is ``price_per_hour`` multiplied by the hours since
    ``rented_at``. The internet part charges the uploaded video bytes at
    ``inet_up_cost``; the downloaded image is not visible in the server row, so
    it stays in the bill instead of being guessed. Traffic is stored in decimal
    gigabytes.
    """
    rented_at = _moment(server.rented_at)
    hours = max(0.0, (now - rented_at).total_seconds() / 3600)
    inet_gb = server.bytes / _GB
    return server.price_per_hour * hours, inet_gb * server.inet_up_cost, inet_gb


def run_manager(
    connection: Connection,
    *,
    data_dir: Path,
    generator: GeneratorSettings,
    now: datetime,
    provider: VastProvider | None = None,
) -> ManagerReport:
    """Run one manager tick against the generation tables.

    Args:
        connection: Open connection to the operational database.
        data_dir: Root of the runtime data directory, usually ``app_data``.
        generator: Global generator settings with ``max_servers``,
            ``items_per_server``, ceilings and timeouts.
        now: Current aware UTC time of the tick.
        provider: Vast.ai client; tests inject a fake one and the flow creates
            the CLI client only when it has to spend or destroy something.

    Returns:
        Counters of killed servers, rented servers, created orders and the
        failed rent attempt, if any.
    """
    to_kill = store.to_kill_servers(connection)
    queued = store.queued_video_count(connection)
    refills = [
        (state, _top_up_need(connection, state))
        for state in store.active_supplier_states(connection)
    ]
    if not to_kill and queued == 0 and not any(need > 0 for _, need in refills):
        logger.bind(flow=_FLOW).info("Менеджеру генерации нечего делать")
        return ManagerReport(idle=True)

    killed = _kill_servers(
        connection,
        to_kill,
        generator=generator,
        now=now,
        provider=provider,
    )
    orders = _top_up_suppliers(connection, refills, data_dir=data_dir, now=now)
    rented, failures = _rent_server(
        connection,
        data_dir=data_dir,
        generator=generator,
        now=now,
        provider=provider,
    )
    report = ManagerReport(
        killed=killed,
        rented=rented,
        orders=orders,
        rent_failures=failures,
    )
    logger.bind(
        flow=_FLOW,
        killed=report.killed,
        rented=report.rented,
        orders=report.orders,
        rent_failures=report.rent_failures,
    ).info(
        "Менеджер генерации: убито {}, арендовано {}, заказов {}, неудачных аренд {}",
        report.killed,
        report.rented,
        report.orders,
        report.rent_failures,
    )
    if not any((report.killed, report.rented, report.orders, report.rent_failures)):
        logger.bind(flow=_FLOW).warning("У менеджера была работа, но тик не сдвинул ничего")
    return report


def _kill_servers(
    connection: Connection,
    servers: list[GenServer],
    *,
    generator: GeneratorSettings,
    now: datetime,
    provider: VastProvider | None,
) -> int:
    """Destroy every ``to_kill`` server and store its final metrics."""
    killed = 0
    for server in servers:
        if server.contract_id is not None:
            provider = provider or _vast_provider(generator)
            try:
                destroy_server(provider, server.contract_id)
            except RentError as ex:
                logger.bind(
                    flow=_FLOW,
                    server_id=server.id,
                    contract_id=server.contract_id,
                    error=ex,
                    error_type=type(ex).__name__,
                ).warning(
                    "Сервер {} не убит, повтор на следующем тике",
                    server.id,
                )
                continue
        cost_server, cost_inet, inet_gb = server_costs(server, now)
        if not store.finish_server_kill(
            connection,
            server_id=server.id,
            cost_server_usd=cost_server,
            cost_inet_usd=cost_inet,
            inet_gb=inet_gb,
            now=now,
        ):
            continue
        connection.commit()
        killed += 1
        logger.bind(
            flow=_FLOW,
            server_id=server.id,
            reason=server.kill_reason,
            items=server.items_downloaded,
            bytes=server.bytes,
            cost_server_usd=cost_server,
            cost_inet_usd=cost_inet,
        ).info("Сервер {} убит: {}", server.id, server.kill_reason)
        _count_ready_timeout(connection, server, generator=generator, now=now)
    return killed


def _top_up_suppliers(
    connection: Connection,
    refills: list[tuple[SupplierState, int]],
    *,
    data_dir: Path,
    now: datetime,
) -> int:
    """Insert the automatic orders of active suppliers below their threshold."""
    created = 0
    for state, need in refills:
        if need <= 0:
            continue
        supplier_id = state.supplier_id
        try:
            plan_order(
                connection,
                data_dir=data_dir,
                supplier_id=supplier_id,
                count=need,
                source=store.SOURCE_AUTO,
                now=now,
            )
        except (SupplierError, ValueError) as ex:
            logger.bind(
                flow=_FLOW,
                supplier_id=supplier_id,
                error=ex,
                error_type=type(ex).__name__,
            ).error("Автодобор поставщика {} не создан: {}", supplier_id, ex)
            continue
        connection.commit()
        created += 1
        logger.bind(flow=_FLOW, supplier_id=supplier_id, requested=need).info(
            "Автодобор поставщика {}: заказано {} роликов",
            supplier_id,
            need,
        )
    return created


def _rent_server(
    connection: Connection,
    *,
    data_dir: Path,
    generator: GeneratorSettings,
    now: datetime,
    provider: VastProvider | None,
) -> tuple[int, int]:
    """Rent at most one server when live servers are fewer than the queue asks.

    Returns:
        ``(rented, failures)``: one successful rental or one failed attempt.
    """
    live = len(store.live_servers(connection))
    queued = store.queued_video_count(connection)
    needed = servers_needed(queued, generator.items_per_server, generator.max_servers)
    if live >= needed:
        return 0, 0
    work = store.queued_videos(connection, limit=1)
    if not work:
        return 0, 0
    supplier_id = work[0].supplier_id
    try:
        data = load_supplier_data(data_dir, supplier_id, settings=generator)
        rented = rent_server(
            provider or _vast_provider(generator),
            data.server,
            items_per_server=generator.items_per_server,
            ssh_key="",
            now=now,
        )
    except (RentError, SupplierError, ValueError) as ex:
        _register_rent_failure(connection, supplier_id, str(ex), now=now)
        logger.bind(
            flow=_FLOW,
            supplier_id=supplier_id,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Аренда сервера не удалась: {}", ex)
        return 0, 1
    server_id = store.new_video_key()
    store.create_server(
        connection,
        server_id=server_id,
        contract_id=rented.contract_id,
        gpu=rented.gpu,
        price_per_hour=rented.price_per_hour,
        inet_up_cost=rented.inet_up_cost,
        inet_down_cost=rented.inet_down_cost,
        ssh_key=rented.ssh_key,
        now=now,
    )
    if rented.ip is not None and rented.port is not None:
        store.bind_server_contract(
            connection,
            server_id=server_id,
            contract_id=rented.contract_id,
            ip=rented.ip,
            port=rented.port,
        )
    store.reset_rent_failures(connection, supplier_id=supplier_id, now=now)
    connection.commit()
    logger.bind(
        flow=_FLOW,
        server_id=server_id,
        contract_id=rented.contract_id,
        gpu=rented.gpu,
        price_per_hour=rented.price_per_hour,
        supplier_id=supplier_id,
    ).info("Арендован сервер {} под {} роликов", rented.contract_id, generator.items_per_server)
    return 1, 0


def _top_up_need(connection: Connection, state: SupplierState) -> int:
    """Return the automatic order size of one active supplier."""
    available = raw_pool.count_unclaimed_raw_items(
        connection,
        supplier_id=state.supplier_id,
        content_type=ContentType.VIDEO.value,
    )
    pending = store.pending_video_count(connection, supplier_id=state.supplier_id)
    return top_up_count(
        target=state.target,
        threshold=state.threshold,
        available=available,
        pending=pending,
    )


def _count_ready_timeout(
    connection: Connection,
    server: GenServer,
    *,
    generator: GeneratorSettings,
    now: datetime,
) -> None:
    """Count a server that never came up as one failed rental attempt."""
    if server.active_at is not None:
        return
    if now - _moment(server.rented_at) < timedelta(seconds=generator.server_ready_timeout):
        return
    supplier_id = store.server_supplier_id(connection, server.id)
    if supplier_id is None:
        return
    reason = f"сервер не поднялся за {generator.server_ready_timeout // 60} мин и убит"
    _register_rent_failure(connection, supplier_id, reason, now=now)


def _register_rent_failure(
    connection: Connection,
    supplier_id: str,
    reason: str,
    *,
    now: datetime,
) -> None:
    """Count one failed rent and alert once the streak reaches three."""
    streak = store.record_rent_failure(connection, supplier_id=supplier_id, now=now)
    connection.commit()
    logger.bind(flow=_FLOW, supplier_id=supplier_id, streak=streak, reason=reason).warning(
        "Неудачных аренд подряд: {} ({})",
        streak,
        reason,
    )
    if streak < RENT_FAIL_ALERT_STREAK:
        return
    text = f"не удалось арендовать сервер ({streak} попыток подряд) у {supplier_id}: {reason}"
    send_alert(AlertKind.RENT_FAILED, text, now=now)


def _vast_provider(generator: GeneratorSettings) -> VastProvider:
    """Create the Vast.ai CLI client only when the tick spends or destroys."""
    token = "" if generator.vast_api_token is None else generator.vast_api_token.get_secret_value()
    return VastProvider(token)


def _moment(value: str) -> datetime:
    """Parse a stored ISO timestamp and assume UTC when it carries no zone."""
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


__all__ = [
    "ManagerReport",
    "RENT_FAIL_ALERT_STREAK",
    "run_manager",
    "server_costs",
    "servers_needed",
    "top_up_count",
]
