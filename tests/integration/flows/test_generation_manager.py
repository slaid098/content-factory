"""Generation manager flow: idle exit, teardown, rental, top-up and failures."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from content_factory.config.settings import GeneratorSettings
from content_factory.db import raw_pool
from content_factory.db.connection import connect
from content_factory.exceptions.generator import RentError
from content_factory.flows.generation_manager.flow import generation_manager
from content_factory.schemas.database.port import Connection
from content_factory.schemas.notify.alert import AlertKind
from content_factory.services.generation import manager, store
from content_factory.services.generation.order import plan_order

_NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
_SUPPLIER = "h3_video"
_ROOT = Path(__file__).parents[3]
_FIXTURE = _ROOT / "tests/integration/flows/fixtures/h3_video"

_OFFER: dict[str, Any] = {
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


class _Provider:
    """In-memory Vast.ai account that records searches, rentals and teardown."""

    def __init__(
        self,
        *,
        offers: list[dict[str, Any]] | None = None,
        search_error: RentError | None = None,
        create_error: RentError | None = None,
    ) -> None:
        self.offers = [_OFFER] if offers is None else offers
        self.search_error = search_error
        self.create_error = create_error
        self.searches = 0
        self.created: list[dict[str, Any]] = []
        self.destroyed: list[str] = []

    def search_offers(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the configured offers or the configured search error."""
        self.searches += 1
        if self.search_error is not None:
            raise self.search_error
        return [dict(offer) for offer in self.offers]

    def create_instance(self, config: dict[str, Any]) -> str:
        """Return a growing contract id or the configured rental error."""
        if self.create_error is not None:
            raise self.create_error
        self.created.append(dict(config))
        return f"contract-{len(self.created)}"

    def show_instance(self, contract_id: str) -> dict[str, Any]:
        """Model an instance that is absent until the status flow sees it."""
        raise RentError(f"instance {contract_id} not found")

    def destroy_instance(self, contract_id: str) -> bool:
        """Record the destroyed contract."""
        self.destroyed.append(contract_id)
        return True


@pytest.fixture
def data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Copy the supplier fixture and point every flow at an isolated data dir."""
    shutil.copytree(_FIXTURE / "suppliers" / _SUPPLIER, tmp_path / "suppliers" / _SUPPLIER)
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    for name in (
        "CONTENT_FACTORY_DATABASE_URL",
        "GENERATOR_MAX_SERVERS",
        "GENERATOR_ITEMS_PER_SERVER",
        "VAST_API_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.fixture
def connection(data_dir: Path) -> Iterator[Connection]:
    """Open the migrated operational database of one test."""
    opened = connect(data_dir / "db" / "db.sqlite3")
    try:
        yield opened
    finally:
        opened.close()


def _order(
    connection: Connection,
    data_dir: Path,
    *,
    count: int = 1,
    source: str = store.SOURCE_MANUAL,
    now: datetime = _NOW,
) -> tuple[store.GenOrder, tuple[store.GenVideo, ...]]:
    """Plan and insert one running order from the supplier fixture."""
    return plan_order(
        connection,
        data_dir=data_dir,
        supplier_id=_SUPPLIER,
        count=count,
        source=source,
        now=now,
    )


def _raw_item(
    connection: Connection,
    data_dir: Path,
    raw_id: str,
    *,
    variant_id: str = "shy",
) -> None:
    """Insert one verified free raw item and its file."""
    path = data_dir / "raw" / _SUPPLIER / variant_id / f"{raw_id}.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"raw")
    raw_pool.insert_raw_item(
        connection,
        raw_id=raw_id,
        supplier_id=_SUPPLIER,
        variant_id=variant_id,
        content_type="video",
        path=str(path.relative_to(data_dir)),
        meta={"prompt_key": variant_id},
        now=_NOW,
    )


def _run(provider: _Provider, now: datetime = _NOW) -> str:
    """Call the flow body with an injected Vast.ai account."""
    return generation_manager.fn(provider=provider, now=now)


def test_idle_tick_exits_without_a_vast_call(connection: Connection) -> None:
    provider = _Provider()

    assert _run(provider) == "killed=0 rented=0 orders=0"
    assert provider.searches == 0
    assert provider.created == []
    assert store.live_servers(connection) == []


def test_queued_work_rents_one_server_at_max_servers_one(
    connection: Connection,
    data_dir: Path,
) -> None:
    _order(connection, data_dir, count=60)
    connection.commit()
    provider = _Provider()

    assert _run(provider) == "killed=0 rented=1 orders=0"
    servers = store.live_servers(connection)
    assert len(servers) == 1
    assert servers[0].status == store.SERVER_RENTING
    assert servers[0].contract_id == "contract-1"
    assert servers[0].gpu == "RTX 5090"
    assert servers[0].price_per_hour == pytest.approx(0.6)
    assert len(provider.created) == 1

    assert _run(provider) == "killed=0 rented=0 orders=0"
    assert len(store.live_servers(connection)) == 1
    assert len(provider.created) == 1


def test_manual_order_rents_while_the_supplier_is_paused(
    connection: Connection,
    data_dir: Path,
) -> None:
    store.ensure_supplier_state(
        connection,
        supplier_id=_SUPPLIER,
        target=5,
        threshold=3,
        now=_NOW,
    )
    _order(connection, data_dir, count=1)
    connection.commit()
    provider = _Provider()

    _run(provider)

    state = store.get_supplier_state(connection, _SUPPLIER)
    assert state is not None
    assert state.mode == store.SUPPLIER_PAUSED
    assert len(provider.created) == 1
    assert len(store.live_servers(connection)) == 1
    assert _order_count(connection) == 1


def test_active_supplier_orders_target_minus_free_raw_and_pending(
    connection: Connection,
    data_dir: Path,
) -> None:
    store.ensure_supplier_state(
        connection,
        supplier_id=_SUPPLIER,
        target=5,
        threshold=3,
        now=_NOW,
    )
    connection.execute(
        "UPDATE gen_supplier_state SET mode = ? WHERE supplier_id = ?",
        (store.SUPPLIER_ACTIVE, _SUPPLIER),
    )
    for raw_id in ("raw-1", "raw-2", "raw-3"):
        _raw_item(connection, data_dir, raw_id)
    connection.commit()
    raw_pool.claim_raw_item(
        connection,
        supplier_id=_SUPPLIER,
        content_type="video",
        supplier_variant_id="shy",
        profile_id="dating/profile_1",
        variant_id="video",
        item_key="item-1",
        now=_NOW,
    )
    _, videos = _order(connection, data_dir, count=2)
    key = videos[0].key
    store.mark_submitted(connection, key=key, server_id="gone", prompt_id="p-1", now=_NOW)
    store.mark_downloaded(
        connection,
        key=key,
        file_path="generated/h3_video/video.mp4",
        size_bytes=10,
        download_ms=5,
        now=_NOW,
    )
    connection.commit()

    report = manager.run_manager(
        connection,
        data_dir=data_dir,
        generator=_generator(),
        now=_NOW,
        provider=_Provider(),
    )

    auto = connection.execute(
        "SELECT requested FROM gen_orders WHERE source = ?",
        (store.SOURCE_AUTO,),
    ).fetchall()
    assert report.orders == 1
    assert [int(row[0]) for row in auto] == [1]


def test_three_failed_rents_send_one_alert_and_success_resets_streak(
    connection: Connection,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _order(connection, data_dir, count=1)
    connection.commit()
    alerts: list[tuple[AlertKind, str]] = []
    monkeypatch.setattr(
        manager,
        "send_alert",
        lambda kind, text, **kwargs: alerts.append((kind, text)),
    )
    broken = _Provider(create_error=RentError("Vast.ai недоступен"))

    for _ in range(3):
        _run(broken)

    state = store.get_supplier_state(connection, _SUPPLIER)
    assert state is not None
    assert state.rent_fail_streak == 3
    assert [kind for kind, _ in alerts] == [AlertKind.RENT_FAILED]
    assert "Vast.ai недоступен" in alerts[0][1]

    _run(_Provider())

    state = store.get_supplier_state(connection, _SUPPLIER)
    assert state is not None
    assert state.rent_fail_streak == 0
    assert len(alerts) == 1


def test_to_kill_server_is_killed_with_metrics_and_without_a_done_alert(
    connection: Connection,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rented_at = _NOW - timedelta(hours=2)
    store.create_server(
        connection,
        server_id="srv-1",
        contract_id="contract-1",
        gpu="RTX 5090",
        price_per_hour=0.5,
        inet_up_cost=0.002,
        inet_down_cost=0.001,
        ssh_key="",
        now=rented_at,
    )
    store.activate_server(connection, server_id="srv-1", now=rented_at + timedelta(minutes=1))
    _, videos = _order(connection, data_dir, count=1)
    store.assign_server(connection, server_id="srv-1", limit=1)
    key = videos[0].key
    store.mark_submitted(
        connection,
        key=key,
        server_id="srv-1",
        prompt_id="prompt-1",
        now=_NOW - timedelta(minutes=10),
    )
    store.mark_downloaded(
        connection,
        key=key,
        file_path="generated/h3_video/video.mp4",
        size_bytes=1_000_000_000,
        download_ms=1_000,
        now=_NOW - timedelta(minutes=5),
    )
    store.request_server_kill(
        connection,
        server_id="srv-1",
        reason="все ролики скачаны",
        now=_NOW - timedelta(minutes=1),
    )
    connection.commit()
    alerts: list[tuple[AlertKind, str]] = []
    monkeypatch.setattr(
        manager,
        "send_alert",
        lambda kind, text, **kwargs: alerts.append((kind, text)),
    )
    provider = _Provider()

    assert _run(provider, now=_NOW) == "killed=1 rented=0 orders=0"

    killed = store.get_server(connection, "srv-1")
    assert killed is not None
    assert killed.status == store.SERVER_KILLED
    assert killed.killed_at == _NOW.isoformat()
    assert killed.kill_reason == "все ролики скачаны"
    assert killed.items_downloaded == 1
    assert killed.bytes == 1_000_000_000
    assert killed.cost_server_usd == pytest.approx(1.0)
    assert killed.inet_gb == pytest.approx(1.0)
    assert killed.cost_inet_usd == pytest.approx(0.002)
    assert provider.destroyed == ["contract-1"]
    assert alerts == []


def test_server_that_never_came_up_counts_as_one_failed_rent(
    connection: Connection,
    data_dir: Path,
) -> None:
    rented_at = _NOW - timedelta(minutes=61)
    store.create_server(
        connection,
        server_id="srv-1",
        contract_id="contract-1",
        gpu="RTX 5090",
        price_per_hour=0.5,
        inet_up_cost=0.002,
        inet_down_cost=0.001,
        ssh_key="",
        now=rented_at,
    )
    _, videos = _order(connection, data_dir, count=1)
    store.assign_server(connection, server_id="srv-1", limit=1)
    key = videos[0].key
    store.mark_submitted(connection, key=key, server_id="srv-1", prompt_id="p-1", now=_NOW)
    store.mark_downloaded(
        connection,
        key=key,
        file_path="generated/h3_video/video.mp4",
        size_bytes=1,
        download_ms=1,
        now=_NOW,
    )
    store.request_server_kill(
        connection,
        server_id="srv-1",
        reason="сервер не поднялся",
        now=_NOW,
    )
    connection.commit()
    provider = _Provider()

    assert _run(provider) == "killed=1 rented=0 orders=0"

    state = store.get_supplier_state(connection, _SUPPLIER)
    assert state is not None
    assert state.rent_fail_streak == 1
    killed = store.get_server(connection, "srv-1")
    assert killed is not None
    assert killed.status == store.SERVER_KILLED


def _order_count(connection: Connection) -> int:
    row = connection.execute("SELECT COUNT(*) FROM gen_orders").fetchone()
    return 0 if row is None else int(row[0])


def _generator() -> GeneratorSettings:
    """Return the generator settings with the agreed global defaults."""
    return GeneratorSettings()
