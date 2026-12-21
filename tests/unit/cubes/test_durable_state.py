"""Hermetic tests of durable item state, active leases and server teardown."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import production_items as queue
from content_factory.db.connection import connect
from content_factory.exceptions.generator import RentError
from content_factory.services.cubes.server_tracker import PassServerTracker
from content_factory.services.cubes.state import ItemStatePort

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


class _Journal:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    def destroying(self, server_id: str, error: str | None = None) -> None:
        self.events.append(("destroying", (server_id, error)))

    def destroyed(self, server_id: str) -> None:
        self.events.append(("destroyed", server_id))

    def lost_by_contract(self, contract_id: str, error: str | None = None) -> None:
        self.events.append(("lost", (contract_id, error)))

    def get_by_contract(self, contract_id: str) -> None:
        del contract_id
        return None


class _Provider:
    def __init__(self, *, fail_destroy: bool = False) -> None:
        self.instances: dict[str, dict[str, Any]] = {
            "c1": {"id": "c1", "label": "content-factory-generator"}
        }
        self.fail_destroy = fail_destroy
        self.destroyed: list[str] = []

    def show_instance(self, contract_id: str) -> dict[str, Any]:
        instance = self.instances.get(str(contract_id))
        if instance is None:
            raise RentError(f"Instance {contract_id} not found")
        return dict(instance)

    def list_instances(self) -> list[dict[str, Any]]:
        return [dict(instance) for instance in self.instances.values()]

    def destroy_instance(self, contract_id: str) -> bool:
        self.destroyed.append(str(contract_id))
        if self.fail_destroy:
            return False
        self.instances.pop(str(contract_id), None)
        return True


def _connection(tmp_path: Path) -> Any:
    return connect(tmp_path / "data" / DB_DIR / DB_FILENAME)


def _seed_claimed(
    connection: Any,
    *,
    item_key: str = "item-1",
    state: dict[str, Any] | None = None,
    lease_ttl: timedelta | None = None,
) -> queue.ProductionItem:
    queue.enqueue(
        connection,
        profile_id="dating/profile_1",
        variant_id="main",
        item_key=item_key,
        step_id="step-1",
        inputs={"prompt": "hello"},
        state=state,
        now=_NOW,
    )
    claim_kwargs: dict[str, Any] = {}
    if lease_ttl is not None:
        claim_kwargs["lease_ttl"] = lease_ttl
    claimed = queue.claim(
        connection,
        profile_id="dating/profile_1",
        owner="worker-1",
        now=_NOW,
        limit=5,
        variant_id="main",
        step_id="step-1",
        **claim_kwargs,
    )
    connection.commit()
    return next(row for row in claimed if row.item_key == item_key)


def test_item_state_port_checkpoints_state_of_live_leased_row(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        row = _seed_claimed(connection)
        port = ItemStatePort()
        port.bind(connection, [row], owner="worker-1", now=_NOW)

        assert port.checkpoint(
            "item-1",
            {"server": {"contract_id": "c1"}},
            reason="сервер арендован",
            data={"contract_id": "c1"},
        )
        stored = queue.get_item(
            connection,
            profile_id=row.profile_id,
            variant_id=row.variant_id,
            item_key=row.item_key,
            step_id=row.step_id,
        )
        assert stored is not None
        assert stored.state == {"server": {"contract_id": "c1"}}
        assert stored.status == queue.STATUS_RUNNING
        assert stored.lease_owner == "worker-1"
        assert stored.lease_until == row.lease_until
        events = queue.list_journal(
            connection,
            profile_id=row.profile_id,
            variant_id=row.variant_id,
            item_key=row.item_key,
            step_id=row.step_id,
        )
        state_events = [entry for entry in events if entry.event == queue.EVENT_STATE]
        assert len(state_events) == 1
        assert state_events[0].reason == "сервер арендован"
        assert state_events[0].data["contract_id"] == "c1"
    finally:
        connection.close()


def test_item_state_checkpoint_rejects_foreign_owner_and_expired_lease(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        row = _seed_claimed(connection, lease_ttl=timedelta(seconds=30))
        port = ItemStatePort()
        port.bind(connection, [row], owner="other-worker", now=_NOW)
        assert not port.checkpoint("item-1", {"x": 1}, reason="чужой")
        connection.execute(
            "UPDATE production_items SET lease_until = ? WHERE item_key = ?",
            ((_NOW - timedelta(seconds=1)).isoformat(), "item-1"),
        )
        connection.commit()
        port.bind(connection, [row], owner="worker-1", now=_NOW)
        assert not port.checkpoint("item-1", {"x": 2}, reason="просрочен")
        stored = queue.get_item(
            connection,
            profile_id=row.profile_id,
            variant_id=row.variant_id,
            item_key=row.item_key,
            step_id=row.step_id,
        )
        assert stored is not None
        assert stored.state == {}
    finally:
        connection.close()


def test_active_server_contracts_only_covers_running_rows_with_live_lease(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        live = _seed_claimed(
            connection,
            item_key="live",
            state={"server": {"contract_id": "c-live"}},
            lease_ttl=timedelta(hours=1),
        )
        expired = _seed_claimed(
            connection,
            item_key="expired",
            state={"server": {"contract_id": "c-expired"}},
            lease_ttl=timedelta(hours=1),
        )
        _seed_claimed(
            connection,
            item_key="queued",
            state={"server": {"contract_id": "c-queued"}},
        )
        connection.execute(
            "UPDATE production_items SET lease_until = ? WHERE item_key = ?",
            ((_NOW - timedelta(minutes=5)).isoformat(), expired.item_key),
        )
        queue.mark_ok(
            connection,
            profile_id=live.profile_id,
            variant_id=live.variant_id,
            item_key="queued",
            step_id=live.step_id,
            owner="worker-1",
            now=_NOW,
            outputs={},
            final=True,
        )
        connection.commit()

        assert queue.active_server_contracts(connection, _NOW) == {"c-live"}
    finally:
        connection.close()


def test_server_tracker_adopted_teardown_marks_destroyed_and_is_idempotent() -> None:
    provider = _Provider()
    journal = _Journal()
    tracker = PassServerTracker(
        provider=provider,
        journal=journal,
        sleep=lambda _seconds: None,
    )
    tracker.record_link(
        {"contract_id": "c1", "ip": "1.2.3.4", "port": 40000},
        server_id="row-1",
    )

    tracker.destroy_all()
    tracker.destroy_all()

    assert provider.destroyed == ["c1"]
    assert provider.instances == {}
    assert journal.events == [
        ("destroying", ("row-1", None)),
        ("destroyed", "row-1"),
    ]
    assert tracker.current_ref() is None


def test_server_tracker_failed_adopted_destroy_leaves_destroying_with_error() -> None:
    provider = _Provider(fail_destroy=True)
    journal = _Journal()
    tracker = PassServerTracker(provider=provider, journal=journal, sleep=lambda _seconds: None)
    tracker.record_link({"contract_id": "c1"}, server_id="row-1")

    tracker.destroy_all()

    assert provider.instances == {"c1": {"id": "c1", "label": "content-factory-generator"}}
    assert [event[0] for event in journal.events] == ["destroying", "destroying"]
    assert journal.events[0][1] == ("row-1", None)
    error = journal.events[-1][1][1]
    assert error and "не уничтожен" in error


def test_server_tracker_pending_session_is_destroyed_on_finally() -> None:
    events: list[str] = []

    class _Session:
        def destroy(self) -> None:
            events.append("destroy")

    tracker = PassServerTracker()
    tracker.record_session(_Session())
    tracker.destroy_all()

    assert events == ["destroy"]
    assert tracker.rent_allowed("dating/profile_1") is False


def test_server_tracker_candidates_are_global_per_pass_and_rent_blocked() -> None:
    tracker = PassServerTracker()
    tracker.set_candidate(
        {"contract_id": "c1"},
        server_id="row-1",
        profile="dating/profile_1",
    )

    assert tracker.rent_allowed("dating/profile_1") is False
    assert tracker.rent_allowed("dating/profile_2") is False
    assert tracker.take_candidate(profile="dating/profile_2") is None
    entry = tracker.take_candidate(profile="dating/profile_1")
    assert entry is not None
    assert entry.server_id == "row-1"
    tracker.record_link(entry.link, server_id="row-1")
    assert tracker.rent_allowed("dating/profile_2") is False
    tracker.set_candidate({"contract_id": "c2"}, profile="dating/profile_2")
    assert tracker.take_candidate(profile="dating/profile_2") is None


def test_server_tracker_lost_marks_journal_lost_blocks_rent_and_forgets() -> None:
    provider = _Provider()
    journal = _Journal()
    tracker = PassServerTracker(provider=provider, journal=journal, sleep=lambda _seconds: None)
    tracker.record_link({"contract_id": "c1"}, server_id="row-1")

    assert tracker.mark_lost("c1", "health failed") is True
    tracker.destroy_all()

    assert journal.events == [("lost", ("c1", "health failed"))]
    assert provider.destroyed == []
    assert tracker.current_ref() is None
    assert tracker.rent_allowed("dating/profile_1") is False


def test_server_tracker_does_not_destroy_foreign_instance_on_adopted_teardown() -> None:
    provider = _Provider()
    provider.instances["c1"] = {"id": "c1", "label": "partner"}
    journal = _Journal()
    tracker = PassServerTracker(provider=provider, journal=journal, sleep=lambda _seconds: None)
    tracker.record_link({"contract_id": "c1"}, server_id="row-1")

    tracker.destroy_all()

    assert provider.instances == {"c1": {"id": "c1", "label": "partner"}}
    assert provider.destroyed == []
    assert all(event[0] != "destroyed" for event in journal.events)


@pytest.mark.parametrize("contract_id", ["c1"])
def test_server_tracker_skips_adopted_instance_when_provider_lookup_fails(
    contract_id: str,
) -> None:
    del contract_id
    provider = _Provider()
    journal = _Journal()
    tracker = PassServerTracker(provider=provider, journal=journal, sleep=lambda _seconds: None)
    tracker.record_link({"contract_id": "c1"}, server_id="row-1")

    original = provider.show_instance

    def broken(contract: str) -> dict[str, Any]:
        if contract == "c1":
            raise RuntimeError("provider unavailable")
        return original(contract)

    provider.show_instance = broken  # type: ignore[method-assign]
    tracker.destroy_all()

    assert provider.destroyed == []
    assert all(event[0] != "destroyed" for event in journal.events)
