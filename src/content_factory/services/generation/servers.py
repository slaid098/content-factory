"""Rented server journal of the generation rework.

A server row starts as ``renting``, becomes ``active`` after the first health
reply, moves to ``to_kill`` and ends as ``killed`` with its final metrics.
Every transition is a conditional ``UPDATE``: a second flow that lost the race
gets ``False`` and never repeats the action. The unique contract index stops
two rows from binding the same Vast.ai contract.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from content_factory.schemas.database.port import Connection
from content_factory.schemas.generation.server import GenServer
from content_factory.services.generation.records import (
    METRICS_RETENTION_DAYS,
    SERVER_ACTIVE,
    SERVER_KILLED,
    SERVER_RENTING,
    SERVER_TO_KILL,
    _int_between,
    _iso,
    _non_negative_float,
    _positive_int,
    _server_columns,
    _server_from_row,
    _text,
)


def get_server(connection: Connection, server_id: str) -> GenServer | None:
    """Return one server or ``None``."""
    row = connection.execute(
        f"SELECT {_server_columns()} FROM gen_servers WHERE id = ?",
        (_text(server_id, "server_id"),),
    ).fetchone()
    return None if row is None else _server_from_row(row)


def create_server(
    connection: Connection,
    *,
    server_id: str,
    gpu: str,
    price_per_hour: float,
    inet_up_cost: float,
    inet_down_cost: float,
    ssh_key: str,
    contract_id: str | None = None,
    now: datetime,
) -> GenServer:
    """Insert a ``renting`` server with its Vast.ai contract, price and costs.

    ``ssh_key`` is optional: the new generation talks to ComfyUI over HTTP, so
    an empty key is stored as ``None``. The contract is stored immediately when
    the caller already knows it, otherwise the server would be invisible to the
    teardown of the manager.
    """
    identifier = _text(server_id, "server_id")
    moment = _iso(now)
    gpu_name = _text(gpu, "gpu")
    price = _non_negative_float(price_per_hour, "price_per_hour")
    up_cost = _non_negative_float(inet_up_cost, "inet_up_cost")
    down_cost = _non_negative_float(inet_down_cost, "inet_down_cost")
    key = ssh_key.strip()
    contract = None if contract_id is None else _text(contract_id, "contract_id")
    connection.execute(
        """
        INSERT INTO gen_servers (
            id, contract_id, gpu, status, price_per_hour, inet_up_cost, inet_down_cost,
            ssh_key, rented_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            identifier,
            contract,
            gpu_name,
            SERVER_RENTING,
            price,
            up_cost,
            down_cost,
            key or None,
            moment,
        ),
    )
    return GenServer(
        id=identifier,
        contract_id=contract,
        gpu=gpu_name,
        status=SERVER_RENTING,
        price_per_hour=price,
        inet_up_cost=up_cost,
        inet_down_cost=down_cost,
        ip=None,
        port=None,
        ssh_key=key or None,
        rented_at=moment,
        active_at=None,
        last_health_at=None,
        to_kill_at=None,
        killed_at=None,
        kill_reason=None,
        items_assigned=0,
        items_downloaded=0,
        bytes=0,
        cost_server_usd=0.0,
        cost_inet_usd=0.0,
        inet_gb=0.0,
    )


def bind_server_contract(
    connection: Connection,
    *,
    server_id: str,
    contract_id: str,
    ip: str,
    port: int,
) -> bool:
    """Attach the Vast.ai contract, address and port to a renting server."""
    cursor = connection.execute(
        """
        UPDATE gen_servers
        SET contract_id = ?, ip = ?, port = ?
        WHERE id = ? AND status = ?
        """,
        (
            _text(contract_id, "contract_id"),
            _text(ip, "ip"),
            _int_between(port, 1, 65535, "port"),
            _text(server_id, "server_id"),
            SERVER_RENTING,
        ),
    )
    return cursor.rowcount == 1


def activate_server(connection: Connection, *, server_id: str, now: datetime) -> bool:
    """Move a renting server to ``active`` after the first health reply."""
    cursor = connection.execute(
        """
        UPDATE gen_servers
        SET status = ?, active_at = ?, last_health_at = ?
        WHERE id = ? AND status = ?
        """,
        (
            SERVER_ACTIVE,
            _iso(now),
            _iso(now),
            _text(server_id, "server_id"),
            SERVER_RENTING,
        ),
    )
    return cursor.rowcount == 1


def touch_server_health(connection: Connection, *, server_id: str, now: datetime) -> bool:
    """Record a successful health reply of an active server."""
    cursor = connection.execute(
        "UPDATE gen_servers SET last_health_at = ? WHERE id = ? AND status = ?",
        (_iso(now), _text(server_id, "server_id"), SERVER_ACTIVE),
    )
    return cursor.rowcount == 1


def request_server_kill(
    connection: Connection,
    *,
    server_id: str,
    reason: str,
    now: datetime,
) -> bool:
    """Move a renting or active server to ``to_kill``."""
    cursor = connection.execute(
        """
        UPDATE gen_servers
        SET status = ?, to_kill_at = ?, kill_reason = ?
        WHERE id = ? AND status IN (?, ?)
        """,
        (
            SERVER_TO_KILL,
            _iso(now),
            _text(reason, "kill_reason"),
            _text(server_id, "server_id"),
            SERVER_RENTING,
            SERVER_ACTIVE,
        ),
    )
    return cursor.rowcount == 1


def finish_server_kill(
    connection: Connection,
    *,
    server_id: str,
    cost_server_usd: float,
    cost_inet_usd: float,
    inet_gb: float,
    now: datetime,
) -> bool:
    """Move a ``to_kill`` server to ``killed`` and store its final metrics."""
    cursor = connection.execute(
        """
        UPDATE gen_servers
        SET status = ?, killed_at = ?, cost_server_usd = ?,
            cost_inet_usd = ?, inet_gb = ?
        WHERE id = ? AND status = ?
        """,
        (
            SERVER_KILLED,
            _iso(now),
            _non_negative_float(cost_server_usd, "cost_server_usd"),
            _non_negative_float(cost_inet_usd, "cost_inet_usd"),
            _non_negative_float(inet_gb, "inet_gb"),
            _text(server_id, "server_id"),
            SERVER_TO_KILL,
        ),
    )
    return cursor.rowcount == 1


def active_server(connection: Connection, *, supplier_id: str | None = None) -> GenServer | None:
    """Return the active server of a supplier or the newest active server."""
    query = f"SELECT {_server_columns('s')} FROM gen_servers AS s WHERE s.status = ?"
    params: list[object] = [SERVER_ACTIVE]
    if supplier_id is not None:
        query += """
          AND EXISTS (
              SELECT 1
              FROM gen_videos AS v
              JOIN gen_orders AS o ON o.id = v.order_id
              WHERE v.server_id = s.id AND o.supplier_id = ?
          )
        """
        params.append(_text(supplier_id, "supplier_id"))
    query += " ORDER BY s.active_at DESC, s.id ASC LIMIT 1"
    row = connection.execute(query, params).fetchone()
    return None if row is None else _server_from_row(row)


def to_kill_servers(connection: Connection) -> list[GenServer]:
    """Return every server waiting for the manager to destroy it."""
    rows = connection.execute(
        f"SELECT {_server_columns()} FROM gen_servers WHERE status = ? "
        "ORDER BY to_kill_at ASC, id ASC",
        (SERVER_TO_KILL,),
    ).fetchall()
    return [_server_from_row(row) for row in rows]


def live_servers(connection: Connection) -> list[GenServer]:
    """Return the renting and active servers that occupy a ``max_servers`` slot."""
    rows = connection.execute(
        f"SELECT {_server_columns()} FROM gen_servers WHERE status IN (?, ?) "
        "ORDER BY rented_at ASC, id ASC",
        (SERVER_RENTING, SERVER_ACTIVE),
    ).fetchall()
    return [_server_from_row(row) for row in rows]


def server_supplier_id(connection: Connection, server_id: str) -> str | None:
    """Return the supplier of the first video assigned to a server.

    A server is bound to a supplier through the work it took; a server without
    assigned videos has no supplier to charge a failed rental to.
    """
    row = connection.execute(
        """
        SELECT supplier_id FROM gen_videos
        WHERE server_id = ?
        ORDER BY created_at ASC, key ASC
        LIMIT 1
        """,
        (_text(server_id, "server_id"),),
    ).fetchone()
    return None if row is None else str(row[0])


def purge_generation_older_than(
    connection: Connection,
    *,
    now: datetime,
    days: int = METRICS_RETENTION_DAYS,
) -> int:
    """Delete killed server rows older than ``days`` and return their count."""
    keep = _positive_int(days, "days")
    cutoff = _iso(now - timedelta(days=keep))
    cursor = connection.execute(
        """
        DELETE FROM gen_servers
        WHERE status = ? AND killed_at IS NOT NULL AND killed_at < ?
        """,
        (SERVER_KILLED, cutoff),
    )
    return cursor.rowcount
