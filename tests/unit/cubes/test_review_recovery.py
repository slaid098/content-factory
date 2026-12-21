"""Regression tests for one-server-per-pass and fail-closed teardown."""

from __future__ import annotations

from typing import Any

from content_factory.config.settings import GeneratorSettings
from content_factory.schemas.cubes.contract import CubeContext, CubeItem, CubeOutcomeStatus
from content_factory.services.cubes.server import ServerCube
from content_factory.services.cubes.server_tracker import PassServerTracker


class _OwnInstances:
    def __init__(self, contracts: list[str]) -> None:
        self.left = set(contracts)
        self.created: list[str] = []

    def show_instance(self, contract_id: str) -> dict[str, Any]:
        return {
            "id": contract_id,
            "label": "content-factory-generator",
            "public_ipaddr": "1.2.3.4",
            "ports": {"8188/tcp": [{"HostPort": "40000"}]},
        }

    def list_instances(self) -> list[dict[str, Any]]:
        return [{"id": "c1", "label": "content-factory-generator"}]

    def create_instance(self, config: dict[str, Any]) -> str:
        del config
        self.created.append("new")
        return "c-new"

    def destroy_instance(self, contract_id: str) -> bool:
        self.left.discard(contract_id)
        return True


class _ReadyJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    def ready(self, server_id: str, connection: Any, cost: float | None) -> None:
        del connection, cost
        self.events.append(("ready", server_id))

    def destroying(self, server_id: str, error: str | None = None) -> None:
        self.events.append(("destroying", (server_id, error)))

    def destroyed(self, server_id: str) -> None:
        self.events.append(("destroyed", server_id))

    def lost_by_contract(self, contract_id: str, error: str | None = None) -> None:
        self.events.append(("lost", (contract_id, error)))

    def get_by_contract(self, contract_id: str) -> None:
        del contract_id
        return None


def _settings(tmp_path: Any) -> GeneratorSettings:
    return GeneratorSettings(
        output_dir=tmp_path / "generated",
        vast_api_token="token",
        server_ready_timeout=60,
        comfy_health_timeout=10,
        rent_pool_size=1,
    )


def _profile(name: str) -> dict[str, Any]:
    return {
        "profile": {
            "name": name,
            "gpu": "L40S",
            "image": "img",
            "max_cost": 1.0,
        }
    }


def _server_cube(tmp_path: Any, provider: Any, journal: Any) -> ServerCube:
    return ServerCube(
        _settings(tmp_path),
        provider=provider,
        journal=journal,
        healthy=lambda connection: True,
        sleep=lambda seconds: None,
    )


def _context(tmp_path: Any, tracker: PassServerTracker) -> CubeContext:
    return CubeContext(data_dir=tmp_path / "data", work_dir=tmp_path / "work", servers=tracker)


def test_one_candidate_per_pass_across_profiles(tmp_path: Any) -> None:
    provider = _OwnInstances(["c1", "c2"])
    journal = _ReadyJournal()
    tracker = PassServerTracker(provider=provider, journal=journal, sleep=lambda _s: None)
    tracker.set_candidate({"contract_id": "c1", "ip": "1.2.3.4", "port": 40000}, profile="dating/a")
    tracker.set_candidate({"contract_id": "c2", "ip": "5.6.7.8", "port": 40001}, profile="dating/b")
    cube = _server_cube(tmp_path, provider, journal)

    first = cube.run([CubeItem(key="a")], _profile("dating/a"), context=_context(tmp_path, tracker))
    second = cube.run(
        [CubeItem(key="b")], _profile("dating/b"), context=_context(tmp_path, tracker)
    )

    assert first.outcomes[0].status is CubeOutcomeStatus.OK
    assert second.outcomes[0].status is CubeOutcomeStatus.OK
    assert first.outcomes[0].outputs["server"]["contract_id"] == "c1"
    assert second.outcomes[0].outputs["server"]["contract_id"] == "c1"
    assert provider.created == []
    assert tracker.rent_allowed("dating/a") is False
    assert tracker.rent_allowed("dating/b") is False


def test_rented_pass_does_not_take_candidate_and_returns_retry(tmp_path: Any) -> None:
    provider = _OwnInstances(["c1"])
    journal = _ReadyJournal()
    tracker = PassServerTracker(provider=provider, journal=journal, sleep=lambda _s: None)

    class _Session:
        def destroy(self) -> None:
            return None

    tracker.record_session(_Session())
    tracker.set_candidate({"contract_id": "c2", "ip": "5.6.7.8", "port": 40001}, profile="dating/b")
    cube = _server_cube(tmp_path, provider, journal)

    result = cube.run(
        [CubeItem(key="b")], _profile("dating/b"), context=_context(tmp_path, tracker)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert result.outcomes[0].outputs == {}
    assert tracker.take_candidate(profile="dating/b") is None


def test_adopted_teardown_fails_closed_without_ownership_lookup() -> None:
    destroyed: list[str] = []

    class _NoLookupProvider:
        def destroy_instance(self, contract_id: str) -> bool:
            destroyed.append(contract_id)
            return True

    journal = _ReadyJournal()
    tracker = PassServerTracker(
        provider=_NoLookupProvider(), journal=journal, sleep=lambda _s: None
    )
    tracker.record_link({"contract_id": "c1"}, server_id="row-1")

    tracker.destroy_all()

    assert destroyed == []
    assert [event[0] for event in journal.events] == ["destroying"]
    assert journal.events[0][1][0] == "row-1"
    assert "владение" in (journal.events[0][1][1] or "")
