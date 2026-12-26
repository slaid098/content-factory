"""Recovery tests of generic worker servers and active lease protection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from content_factory.db import generator_runs, generator_servers
from content_factory.db import production_items as queue
from content_factory.db.connection import connect
from content_factory.exceptions.generator import RentError
from content_factory.flows.generator_recovery.recovery import recover
from content_factory.services.cubes.server_tracker import WORKER_RUN_ID
from content_factory.services.generator.vast import GENERATOR_LABEL

_NOW = 1_800_000_000.0
_NOW_DT = datetime.fromtimestamp(_NOW, UTC)


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def _db(tmp_path: Path) -> Any:
    return connect(tmp_path / "db" / "db.sqlite3")


def _instance(
    contract_id: str = "c1",
    *,
    age_minutes: float = 30,
    label: str = GENERATOR_LABEL,
) -> dict[str, Any]:
    return {
        "id": contract_id,
        "label": label,
        "start_date": _NOW - age_minutes * 60,
    }


class _Provider:
    def __init__(
        self,
        instances: list[dict[str, Any]] | None = None,
        *,
        fail_destroy: bool = False,
    ) -> None:
        self.instances = {str(item["id"]): dict(item) for item in instances or []}
        self.destroyed: list[str] = []
        self.fail_destroy = fail_destroy

    def list_instances(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.instances.values()]

    def show_instance(self, contract_id: str) -> dict[str, Any]:
        instance = self.instances.get(str(contract_id))
        if instance is None:
            raise RentError(f"Instance {contract_id} not found")
        return dict(instance)

    def destroy_instance(self, contract_id: str) -> bool:
        self.destroyed.append(str(contract_id))
        if self.fail_destroy:
            return False
        self.instances.pop(str(contract_id), None)
        return True


def _seed_row(
    connection: Any,
    *,
    server_id: str = "s1",
    contract_id: str | None = "c1",
    run_id: str | None = WORKER_RUN_ID,
    minutes_old: float = 11,
    status: str = "ready",
) -> None:
    created = _iso(_NOW - minutes_old * 60)
    generator_servers.insert_renting(
        connection,
        server_id=server_id,
        run_id=run_id,
        profile="dating/profile_1",
        gpu="L40S",
        image="img",
        cost_per_hour=0.4,
        now=created,
    )
    if contract_id is not None:
        generator_servers.bind_contract(connection, server_id, contract_id, created)
    if status in {"ready", "destroying"}:
        generator_servers.mark_ready(
            connection,
            server_id,
            ip="1.2.3.4",
            port=40000,
            gpu="L40S",
            image="img",
            cost_per_hour=0.4,
            now=created,
        )
    if status == "destroying":
        generator_servers.mark_destroying(connection, server_id, created)
    connection.commit()


def _seed_item(
    connection: Any,
    *,
    contract_id: str | None = "c1",
    lease_ttl: timedelta | None = None,
    claim_now: datetime | None = None,
    step_id: str = "comfy",
) -> None:
    state: dict[str, Any] = {}
    if contract_id is not None:
        state = {
            "server": {
                "contract_id": contract_id,
                "ip": "1.2.3.4",
                "port": 40000,
            }
        }
    queue.enqueue(
        connection,
        profile_id="dating/profile_1",
        variant_id="main",
        item_key="item-1",
        step_id=step_id,
        inputs={},
        state=state,
        now=_NOW_DT - timedelta(minutes=20),
    )
    if lease_ttl is not None:
        queue.claim(
            connection,
            profile_id="dating/profile_1",
            owner="worker-1",
            now=claim_now or (_NOW_DT - timedelta(hours=2)),
            limit=1,
            lease_ttl=lease_ttl,
        )
    connection.commit()


def _status(connection: Any, server_id: str = "s1") -> str:
    row = generator_servers.get_row(connection, server_id)
    assert row is not None
    return row.status


def test_active_running_lease_protects_server_attached_to_generic_item(
    tmp_path: Path,
) -> None:
    connection = _db(tmp_path)
    try:
        _seed_row(connection)
        _seed_item(connection, lease_ttl=timedelta(hours=1), claim_now=_NOW_DT)
        provider = _Provider([_instance(age_minutes=30)])

        outcome = recover(connection, provider, now=_NOW)

        assert (outcome.destroyed, outcome.lost, outcome.failed) == (0, 0, 0)
        assert provider.destroyed == []
        assert _status(connection) == generator_servers.READY
    finally:
        connection.close()


def test_expired_lease_allows_grace_reap_of_attached_server(tmp_path: Path) -> None:
    connection = _db(tmp_path)
    try:
        _seed_row(connection, minutes_old=11)
        _seed_item(connection, lease_ttl=timedelta(seconds=30))
        provider = _Provider([_instance(age_minutes=11)])

        outcome = recover(connection, provider, now=_NOW)

        assert (outcome.destroyed, outcome.lost, outcome.failed) == (1, 0, 0)
        assert provider.destroyed == ["c1"]
        assert _status(connection) == generator_servers.DESTROYED
    finally:
        connection.close()


def test_running_row_without_lease_is_not_considered_active(tmp_path: Path) -> None:
    connection = _db(tmp_path)
    try:
        _seed_row(connection, minutes_old=11)
        _seed_item(connection, contract_id="c1")
        connection.execute(
            "UPDATE production_items SET status = 'running', lease_owner = 'w', lease_until = ?",
            (_iso(_NOW - 60),),
        )
        connection.commit()
        provider = _Provider([_instance(age_minutes=11)])

        outcome = recover(connection, provider, now=_NOW)

        assert outcome.destroyed == 1
        assert provider.destroyed == ["c1"]
    finally:
        connection.close()


def test_queued_item_attached_server_is_reaped_only_after_grace(tmp_path: Path) -> None:
    connection = _db(tmp_path)
    try:
        _seed_row(connection, minutes_old=5)
        _seed_item(connection, contract_id="c1")
        provider = _Provider([_instance(age_minutes=5)])

        fresh = recover(connection, provider, now=_NOW)

        assert fresh.destroyed == 0
        assert _status(connection) == generator_servers.READY

        old_provider = _Provider([_instance(age_minutes=11)])
        connection.execute(
            "UPDATE generator_servers SET created_at = ?, updated_at = ? WHERE id = 's1'",
            (_iso(_NOW - 11 * 60), _iso(_NOW - 11 * 60)),
        )
        connection.commit()
        old = recover(connection, old_provider, now=_NOW)

        assert old.destroyed == 1
        assert old_provider.destroyed == ["c1"]
        assert _status(connection) == generator_servers.DESTROYED
    finally:
        connection.close()


def test_retained_server_lease_protects_row_from_recovery_until_deadline(
    tmp_path: Path,
) -> None:
    connection = _db(tmp_path)
    try:
        _seed_row(connection, minutes_old=30)
        generator_servers.mark_retained(connection, "s1", _iso(_NOW + 3600), _iso(_NOW))
        connection.commit()
        provider = _Provider([_instance(age_minutes=30)])

        kept = recover(connection, provider, now=_NOW)

        assert kept.destroyed == 0
        assert provider.destroyed == []
        assert _status(connection) == generator_servers.READY

        generator_servers.mark_retained(connection, "s1", _iso(_NOW - 1), _iso(_NOW))
        connection.commit()
        expired = recover(connection, provider, now=_NOW)

        assert expired.destroyed == 1
        assert provider.destroyed == ["c1"]
        assert _status(connection) == generator_servers.DESTROYED
    finally:
        connection.close()


def test_ttl_reaps_attached_server_even_with_young_instance(tmp_path: Path) -> None:
    connection = _db(tmp_path)
    try:
        _seed_row(connection, minutes_old=7 * 60)
        _seed_item(connection, lease_ttl=timedelta(seconds=30))
        provider = _Provider([_instance(age_minutes=1)])

        outcome = recover(connection, provider, now=_NOW)

        assert outcome.destroyed == 1
        assert provider.destroyed == ["c1"]
    finally:
        connection.close()


def test_worker_destroying_row_is_retried_immediately_but_legacy_follows_grace(
    tmp_path: Path,
) -> None:
    connection = _db(tmp_path)
    try:
        _seed_row(
            connection, server_id="worker", contract_id="cw", status="destroying", minutes_old=1
        )
        _seed_row(
            connection,
            server_id="legacy",
            contract_id="cl",
            run_id="20260101T000000Z",
            status="destroying",
            minutes_old=1,
        )
        provider = _Provider(
            [
                _instance("cw", age_minutes=1),
                _instance("cl", age_minutes=1),
            ]
        )

        outcome = recover(connection, provider, now=_NOW)

        assert outcome.destroyed == 1
        assert provider.destroyed == ["cw"]
        assert _status(connection, "worker") == generator_servers.DESTROYED
        assert _status(connection, "legacy") == generator_servers.DESTROYING
        assert set(provider.instances) == {"cl"}
    finally:
        connection.close()


def test_worker_contractless_renting_row_becomes_lost_after_grace(tmp_path: Path) -> None:
    connection = _db(tmp_path)
    try:
        _seed_row(connection, server_id="old", contract_id=None, status="renting", minutes_old=11)
        _seed_row(connection, server_id="fresh", contract_id=None, status="renting", minutes_old=5)
        provider = _Provider()

        outcome = recover(connection, provider, now=_NOW)

        assert outcome.lost == 1
        assert _status(connection, "old") == generator_servers.LOST
        assert _status(connection, "fresh") == generator_servers.RENTING
    finally:
        connection.close()


def test_partner_manual_and_foreign_servers_are_never_touched(tmp_path: Path) -> None:
    connection = _db(tmp_path)
    try:
        _seed_row(connection, server_id="partner", contract_id="cp", minutes_old=120)
        _seed_row(connection, server_id="manual", contract_id="cm", minutes_old=120)
        _seed_item(connection, contract_id="cp", lease_ttl=timedelta(seconds=30))
        provider = _Provider(
            [
                _instance("cp", age_minutes=120, label="partner"),
                _instance("cm", age_minutes=120, label="manual"),
                _instance("cf", age_minutes=120, label="someone-else"),
            ]
        )

        outcome = recover(connection, provider, now=_NOW)

        assert (outcome.destroyed, outcome.lost, outcome.failed) == (0, 0, 0)
        assert provider.destroyed == []
        assert set(provider.instances) == {"cp", "cm", "cf"}
        assert _status(connection, "partner") == generator_servers.READY
        assert _status(connection, "manual") == generator_servers.READY
    finally:
        connection.close()


def test_legacy_run_is_drained_while_active_recipe_server_is_kept(tmp_path: Path) -> None:
    connection = _db(tmp_path)
    try:
        created = _iso(_NOW - 11 * 60)
        generator_runs.insert_run(
            connection,
            run_id="20260101T000000Z",
            profiles=["dating/profile_1"],
            count=1,
            content_type="video",
            now=created,
        )
        connection.commit()
        _seed_row(connection, server_id="legacy", contract_id="cl", run_id="20260101T000000Z")
        _seed_row(connection, server_id="recipe", contract_id="cr")
        _seed_item(connection, contract_id="cr", lease_ttl=timedelta(hours=1), claim_now=_NOW_DT)
        provider = _Provider([_instance("cl", age_minutes=30), _instance("cr", age_minutes=30)])

        outcome = recover(connection, provider, now=_NOW)

        assert outcome.destroyed == 1
        assert provider.destroyed == ["cl"]
        assert _status(connection, "legacy") == generator_servers.DESTROYED
        assert _status(connection, "recipe") == generator_servers.READY
        run = generator_runs.get_run(connection, "20260101T000000Z")
        assert run is not None
        assert run.status == "failed"
    finally:
        connection.close()


def test_worker_failed_destroy_stays_destroying_with_error_and_retries_next_pass(
    tmp_path: Path,
) -> None:
    connection = _db(tmp_path)
    try:
        _seed_row(connection, status="destroying", minutes_old=1)
        provider = _Provider([_instance(age_minutes=1)], fail_destroy=True)

        first = recover(connection, provider, now=_NOW)

        assert first.failed == 1
        row = generator_servers.get_row(connection, "s1")
        assert row is not None
        assert row.status == generator_servers.DESTROYING
        assert row.last_error is not None
        assert row.destroyed_at is None
        assert set(provider.instances) == {"c1"}

        provider.fail_destroy = False
        second = recover(connection, provider, now=_NOW)

        assert second.destroyed == 1
        assert _status(connection) == generator_servers.DESTROYED
        assert provider.instances == {}
    finally:
        connection.close()
