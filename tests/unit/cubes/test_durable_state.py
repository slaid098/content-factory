"""Hermetic tests of the durable item state port."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import production_items as queue
from content_factory.db.connection import connect
from content_factory.services.cubes.state import ItemStatePort

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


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
            {"step": {"stage": "assembled"}},
            reason="сборка завершена",
            data={"stage": "assembled"},
        )
        stored = queue.get_item(
            connection,
            profile_id=row.profile_id,
            variant_id=row.variant_id,
            item_key=row.item_key,
            step_id=row.step_id,
        )
        assert stored is not None
        assert stored.state == {"step": {"stage": "assembled"}}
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
        assert state_events[0].reason == "сборка завершена"
        assert state_events[0].data["stage"] == "assembled"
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
