"""Hermetic tests of the server rental and adoption cube."""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from content_factory.config.settings import GeneratorSettings
from content_factory.exceptions.cubes import CubePermanentError
from content_factory.exceptions.generator import RentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcomeStatus,
)
from content_factory.schemas.generator.server import ServerConnection
from content_factory.schemas.generator.ssh import SshKey
from content_factory.services.cubes.server import ServerCube
from content_factory.services.cubes.server_profile import _parse_profile
from content_factory.services.cubes.server_shell import (
    COMFY_EMBEDDINGS_DIR,
    COMFY_INPUT_DIR,
    COMFY_OUTPUT_DIR,
    ShellConfigError,
    ShellPermanentError,
    ShellTransientError,
    SshKeyStore,
    SshServerShell,
)
from content_factory.services.cubes.server_tracker import PassServerTracker
from content_factory.services.generator import vast
from content_factory.services.generator.vast_cli import (
    _VastFatal,
    _VastInsufficientBalance,
    _VastTransient,
)

_CONFIG = {
    "profile": {
        "name": "dating/profile_1",
        "gpu": "L40S",
        "image": "ghcr.io/example/comfy:1",
        "max_cost": 1.0,
    },
    "rent": {"disk_space": 80},
}


def _settings(tmp_path: Path, **overrides: Any) -> GeneratorSettings:
    values: dict[str, Any] = {
        "output_dir": tmp_path / "generated",
        "vast_api_token": "token",
        "server_ready_timeout": 60,
        "comfy_health_timeout": 10,
        "rent_pool_size": 1,
    }
    values.update(overrides)
    return GeneratorSettings(**values)


def _context(tmp_path: Path) -> CubeContext:
    return CubeContext(data_dir=tmp_path / "data", work_dir=tmp_path / "work")


class _Journal:
    def __init__(self, events: list[str] | None = None) -> None:
        self.events = events if events is not None else []
        self.lost_contracts: list[str] = []

    def start(self, **kwargs: Any) -> str:
        del kwargs
        self.events.append("renting")
        return "j1"

    def bind(self, server_id: str, contract_id: str) -> None:
        self.events.append(f"bind:{server_id}:{contract_id}")

    def ready(self, server_id: str, connection: Any, cost: float | None) -> None:
        del connection, cost
        self.events.append(f"ready:{server_id}")

    def destroying(self, server_id: str, error: str | None = None) -> None:
        self.events.append(f"destroying:{server_id}:{error}")

    def destroyed(self, server_id: str) -> None:
        self.events.append(f"destroyed:{server_id}")

    def lost(self, server_id: str, error: str | None = None) -> None:
        del error
        self.events.append(f"lost:{server_id}")

    def lost_by_contract(self, contract_id: str, error: str | None = None) -> None:
        del error
        self.lost_contracts.append(contract_id)
        self.events.append(f"lost_by_contract:{contract_id}")


class _ScopedJournal:
    def __init__(self, row: Any) -> None:
        self.row = row
        self.lost_ids: list[str] = []

    def lost(self, server_id: str, error: str | None = None) -> None:
        del error
        self.lost_ids.append(server_id)

    def get_by_contract(self, contract_id: str) -> Any:
        return self.row if contract_id == "c1" else None


class _Provider:
    def __init__(
        self,
        events: list[str] | None = None,
        *,
        offers: list[dict[str, Any]] | None = None,
        instances: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.events = events if events is not None else []
        self.offers = offers if offers is not None else [{"id": "o1", "dph_total": 0.25}]
        self.instances = dict(instances or {})
        self.created: list[dict[str, Any]] = []
        self.destroyed: list[str] = []
        self.destroy_error: Exception | None = None
        self.list_error: Exception | None = None
        self.show_error: Exception | None = None

    def search_offers(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        del query
        return [dict(offer) for offer in self.offers]

    def create_instance(self, config: dict[str, Any]) -> str:
        self.events.append("create")
        self.created.append(dict(config))
        contract_id = f"c{len(self.created)}"
        self.instances[contract_id] = _instance(contract_id)
        return contract_id

    def show_instance(self, contract_id: str) -> dict[str, Any]:
        if self.show_error is not None:
            raise self.show_error
        instance = self.instances.get(str(contract_id))
        if instance is None:
            raise RentError(f"Instance {contract_id} not found")
        return dict(instance)

    def list_instances(self) -> list[dict[str, Any]]:
        if self.list_error is not None:
            raise self.list_error
        return [dict(item) for item in self.instances.values()]

    def destroy_instance(self, contract_id: str) -> bool:
        if self.destroy_error is not None:
            raise self.destroy_error
        self.destroyed.append(str(contract_id))
        self.instances.pop(str(contract_id), None)
        return True


def _instance(
    contract_id: str = "c1", *, label: str | None = "content-factory-generator"
) -> dict[str, Any]:
    return {
        "id": contract_id,
        "public_ipaddr": "1.2.3.4",
        "ports": {"8188/tcp": [{"HostPort": "40000"}]},
        "gpu_name": "L40S",
        "image_uuid": "ghcr.io/example/comfy:1",
        "label": label,
        "start_date": 10.0,
    }


def _cube(
    tmp_path: Path,
    provider: _Provider,
    journal: _Journal,
    *,
    healthy: Any = None,
    settings: GeneratorSettings | None = None,
) -> ServerCube:
    return ServerCube(
        settings or _settings(tmp_path),
        provider=provider,
        journal=journal,
        healthy=healthy or (lambda connection: True),
        sleep=lambda seconds: None,
    )


def test_rental_journals_renting_before_create_binds_and_marks_ready_last(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    provider = _Provider(events)
    journal = _Journal(events)
    items = [CubeItem(key="a"), CubeItem(key="b")]

    result = _cube(tmp_path, provider, journal).run(items, _CONFIG, context=_context(tmp_path))

    assert [outcome.status for outcome in result.outcomes] == [CubeOutcomeStatus.OK] * 2
    assert events == [
        "renting",
        "create",
        "bind:j1:c1",
        "ready:j1",
    ]
    assert len(provider.created) == 1
    assert provider.created[0]["label"] == "content-factory-generator"
    assert provider.destroyed == []
    links = [dict(outcome.outputs["server"]) for outcome in result.outcomes]
    assert (
        links[0]
        == links[1]
        == {
            "contract_id": "c1",
            "ip": "1.2.3.4",
            "port": 40000,
            "gpu": "L40S",
            "image": "ghcr.io/example/comfy:1",
        }
    )


def test_rent_always_uses_one_server_even_with_a_larger_pool_setting(tmp_path: Path) -> None:
    provider = _Provider(offers=[{"id": "o1"}, {"id": "o2"}])
    journal = _Journal()
    items = [CubeItem(key=f"k{index}") for index in range(3)]

    result = _cube(
        tmp_path,
        provider,
        journal,
        settings=_settings(tmp_path, rent_pool_size=4),
    ).run(items, _CONFIG, context=_context(tmp_path))

    assert all(outcome.status is CubeOutcomeStatus.OK for outcome in result.outcomes)
    assert len(provider.created) == 1


def test_reap_stale_only_touches_own_label_instances(tmp_path: Path) -> None:
    own = _instance("old-own", label="content-factory-generator")
    own["start_date"] = 1.0
    foreign = _instance("old-foreign", label="partner")
    foreign["start_date"] = 1.0
    fresh = _instance("fresh-own", label="content-factory-generator")
    fresh["start_date"] = 9_999_999_999.0
    provider = _Provider(instances={"old-own": own, "old-foreign": foreign, "fresh-own": fresh})
    provider.offers = []

    result = _cube(tmp_path, provider, _Journal()).run(
        [CubeItem(key="a")], _CONFIG, context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert provider.destroyed == ["old-own"]
    assert set(provider.instances) == {"old-foreign", "fresh-own"}


def test_adopt_live_own_server_reuses_it_without_renting(tmp_path: Path) -> None:
    provider = _Provider(instances={"c1": _instance("c1")})
    journal = _Journal()
    probes: list[Any] = []

    def healthy(connection: Any) -> bool:
        probes.append(connection)
        return True

    items = [
        CubeItem(
            key="a",
            inputs={
                "server": {
                    "contract_id": "c1",
                    "ip": "1.2.3.4",
                    "port": 40000,
                }
            },
        )
    ]

    result = _cube(tmp_path, provider, journal, healthy=healthy).run(
        items, _CONFIG, context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert provider.created == []
    assert len(probes) == 1
    assert probes[0].contract_id == "c1"
    assert result.outcomes[0].outputs["server"]["contract_id"] == "c1"
    assert result.outcomes[0].outputs["server"]["ip"] == "1.2.3.4"
    assert result.outcomes[0].outputs["server"]["port"] == 40000
    assert result.outcomes[0].outputs["server"]["gpu"] == "L40S"
    assert result.outcomes[0].outputs["server"]["image"] == "ghcr.io/example/comfy:1"


def test_adopt_lost_server_marks_journal_lost_and_returns_retry(tmp_path: Path) -> None:
    provider = _Provider(instances={})
    journal = _Journal()
    items = [
        CubeItem(
            key="a",
            inputs={"server": {"contract_id": "c1", "ip": "1.2.3.4", "port": 40000}},
        )
    ]

    result = _cube(tmp_path, provider, journal).run(items, _CONFIG, context=_context(tmp_path))

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert journal.lost_contracts == ["c1"]
    assert not any(event.startswith("lost:") for event in journal.events)
    assert provider.created == []
    assert provider.destroyed == []


def test_adopt_lost_marks_only_row_bound_to_contract_id(tmp_path: Path) -> None:
    provider = _Provider(instances={})
    journal = _ScopedJournal(SimpleNamespace(id="row-own", contract_id="c1"))
    items = [
        CubeItem(
            key="a",
            inputs={
                "server": {
                    "contract_id": "c1",
                    "ip": "1.2.3.4",
                    "port": 40000,
                    "server_id": "victim-row",
                }
            },
        )
    ]

    result = _cube(tmp_path, provider, journal).run(items, _CONFIG, context=_context(tmp_path))

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert journal.lost_ids == ["row-own"]


def test_adopt_lost_skips_row_with_mismatched_contract_id(tmp_path: Path) -> None:
    provider = _Provider(instances={})
    journal = _ScopedJournal(SimpleNamespace(id="victim-row", contract_id="other"))
    items = [
        CubeItem(
            key="a",
            inputs={
                "server": {
                    "contract_id": "c1",
                    "ip": "1.2.3.4",
                    "port": 40000,
                    "server_id": "victim-row",
                }
            },
        )
    ]

    result = _cube(tmp_path, provider, journal).run(items, _CONFIG, context=_context(tmp_path))

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert journal.lost_ids == []


def test_adopt_overrides_input_address_and_metadata_with_provider_instance(
    tmp_path: Path,
) -> None:
    provider = _Provider(instances={"c1": _instance("c1")})
    probes: list[Any] = []

    def healthy(connection: Any) -> bool:
        probes.append(connection)
        return True

    items = [
        CubeItem(
            key="a",
            inputs={
                "server": {
                    "contract_id": "c1",
                    "ip": "10.0.0.9",
                    "port": 12345,
                    "gpu": "Evil GPU",
                    "image": "evil/image:1",
                }
            },
        )
    ]

    result = _cube(tmp_path, provider, _Journal(), healthy=healthy).run(
        items, _CONFIG, context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert len(probes) == 1
    assert probes[0].ip == "1.2.3.4"
    assert probes[0].port == 40000
    assert result.outcomes[0].outputs["server"]["ip"] == "1.2.3.4"
    assert result.outcomes[0].outputs["server"]["port"] == 40000
    assert result.outcomes[0].outputs["server"]["gpu"] == "L40S"
    assert result.outcomes[0].outputs["server"]["image"] == "ghcr.io/example/comfy:1"


def test_adopt_missing_provider_address_never_probes_input_address(tmp_path: Path) -> None:
    instance = _instance("c1")
    for key in ("public_ipaddr", "ports", "ip", "port"):
        instance.pop(key, None)
    provider = _Provider(instances={"c1": instance})
    probes: list[Any] = []

    def healthy(connection: Any) -> bool:
        probes.append(connection)
        return True

    items = [
        CubeItem(
            key="a",
            inputs={"server": {"contract_id": "c1", "ip": "10.0.0.9", "port": 12345}},
        )
    ]

    result = _cube(tmp_path, provider, _Journal(), healthy=healthy).run(
        items, _CONFIG, context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert probes == []
    assert provider.created == []
    assert provider.destroyed == []


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("lookup", ["show", "list"])
def test_adopt_permanent_provider_error_is_failed_not_retry(
    tmp_path: Path, status: int, lookup: str
) -> None:
    provider = _Provider()
    error = _VastFatal(f"HTTP {status}: unauthorized or forbidden")
    if lookup == "show":
        provider.show_error = error
    else:
        provider.show_instance = None  # type: ignore[method-assign]
        provider.list_error = error
    probes: list[Any] = []

    def healthy(connection: Any) -> bool:
        probes.append(connection)
        return True

    items = [
        CubeItem(
            key="a",
            inputs={"server": {"contract_id": "c1", "ip": "1.2.3.4", "port": 40000}},
        )
    ]

    result = _cube(tmp_path, provider, _Journal(), healthy=healthy).run(
        items, _CONFIG, context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert str(status) in (result.outcomes[0].reason or "")
    assert probes == []
    assert provider.created == []
    assert provider.destroyed == []


@pytest.mark.parametrize(
    "error",
    [
        _VastTransient("temporary outage"),
        _VastInsufficientBalance("balance exhausted"),
    ],
)
def test_adopt_temporary_provider_error_returns_retry(tmp_path: Path, error: RentError) -> None:
    provider = _Provider()
    provider.show_error = error

    items = [
        CubeItem(
            key="a",
            inputs={"server": {"contract_id": "c1", "ip": "1.2.3.4", "port": 40000}},
        )
    ]

    result = _cube(tmp_path, provider, _Journal()).run(items, _CONFIG, context=_context(tmp_path))

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY


def test_adopt_foreign_label_is_failed_without_renting(tmp_path: Path) -> None:
    provider = _Provider(instances={"c1": _instance("c1", label="partner")})
    items = [
        CubeItem(
            key="a",
            inputs={"server": {"contract_id": "c1", "ip": "1.2.3.4", "port": 40000}},
        )
    ]

    result = _cube(tmp_path, provider, _Journal()).run(items, _CONFIG, context=_context(tmp_path))

    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert "label" in (result.outcomes[0].reason or "")
    assert provider.created == []


@pytest.mark.parametrize(
    "instance",
    [
        _instance("c1", label=None),
        {key: value for key, value in _instance("c1").items() if key != "label"},
        _instance("c1", label=""),
    ],
)
def test_adopt_unlabeled_server_is_failed_without_probe_or_teardown(
    tmp_path: Path, instance: dict[str, Any]
) -> None:
    provider = _Provider(instances={"c1": instance})
    probes: list[Any] = []

    def healthy(connection: Any) -> bool:
        probes.append(connection)
        return True

    items = [
        CubeItem(
            key="a",
            inputs={"server": {"contract_id": "c1", "ip": "1.2.3.4", "port": 40000}},
        )
    ]

    result = _cube(tmp_path, provider, _Journal(), healthy=healthy).run(
        items, _CONFIG, context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert "label" in (result.outcomes[0].reason or "")
    assert probes == []
    assert provider.created == []
    assert provider.destroyed == []


def test_adopt_fails_closed_when_provider_cannot_confirm_ownership(tmp_path: Path) -> None:
    probes: list[Any] = []

    def healthy(connection: Any) -> bool:
        probes.append(connection)
        return True

    cube = ServerCube(
        _settings(tmp_path),
        provider=object(),
        journal=_Journal(),
        healthy=healthy,
        sleep=lambda seconds: None,
    )
    items = [
        CubeItem(
            key="a",
            inputs={"server": {"contract_id": "c1", "ip": "1.2.3.4", "port": 40000}},
        )
    ]

    result = cube.run(items, _CONFIG, context=_context(tmp_path))

    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert "владение" in (result.outcomes[0].reason or "")
    assert probes == []


def test_adopt_unhealthy_server_returns_retry(tmp_path: Path) -> None:
    provider = _Provider(instances={"c1": _instance("c1")})
    items = [
        CubeItem(
            key="a",
            inputs={"server": {"contract_id": "c1", "ip": "1.2.3.4", "port": 40000}},
        )
    ]

    result = _cube(
        tmp_path,
        provider,
        _Journal(),
        healthy=lambda connection: False,
    ).run(items, _CONFIG, context=_context(tmp_path))

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert provider.destroyed == []


def test_destroy_success_journals_destroying_then_destroyed(tmp_path: Path) -> None:
    provider = _Provider()
    journal = _Journal()
    cube = _cube(tmp_path, provider, journal)
    cube.run([CubeItem(key="a")], _CONFIG, context=_context(tmp_path))
    assert provider.destroyed == []

    cube.last_session.destroy()

    assert provider.destroyed == ["c1"]
    assert journal.events[-2:] == ["destroying:j1:None", "destroyed:j1"]
    assert cube.last_session._tracked() == set()


def test_destroy_failure_keeps_contract_tracked_and_never_marks_destroyed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _Provider()
    journal = _Journal()
    cube = _cube(tmp_path, provider, journal)
    cube.run([CubeItem(key="a")], _CONFIG, context=_context(tmp_path))

    def failing_destroy(provider_arg: Any, contract_id: str) -> bool:
        del provider_arg, contract_id
        raise RentError("still listed")

    monkeypatch.setattr(vast, "destroy_verified", failing_destroy)

    with pytest.raises(RentError, match="still listed"):
        cube.session.destroy()

    assert cube.session._tracked() == {"c1"}
    assert any(event.startswith("destroying:j1") for event in journal.events)
    assert any(
        "still listed" in event for event in journal.events if event.startswith("destroying:")
    )
    assert not any(event.startswith("destroyed:") for event in journal.events)


def test_empty_batch_does_not_rent_or_load_anything(tmp_path: Path) -> None:
    provider = _Provider()
    journal = _Journal()
    cube = ServerCube(provider=provider, journal=journal, healthy=lambda connection: True)

    result = cube.run([], _CONFIG, context=_context(tmp_path))

    assert result.outcomes == ()
    assert provider.created == []
    assert provider.destroyed == []
    assert journal.events == []


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"profile": "p"},
        {"profile": "p", "gpu": "L40S", "image": "img"},
        {"profile": "p", "gpu": "L40S", "image": "img", "max_cost": 0},
        {"profile": "p", "gpu": "", "image": "img", "max_cost": 1},
        {"profile": "p", "gpu": "L40S", "image": "", "max_cost": 1},
        {"profile": 123, "gpu": "L40S", "image": "img", "max_cost": 1},
        {"profile": "p", "gpu": "L40S", "image": "img", "max_cost": 1, "rent": "x"},
        {
            "profile": "p",
            "gpu": "L40S",
            "image": "img",
            "max_cost": 1,
            "rent": {"disk_space": 0},
        },
        {
            "profile": "p",
            "gpu": "L40S",
            "image": "img",
            "max_cost": 1,
            "rent": {"unknown": 1},
        },
        {"profile": "p", "gpu": "L40S", "image": "img", "max_cost": 1, "unknown": 1},
        {"profile": "p", "gpu": "L40S", "image": "img", "max_cost": 1, "run_id": ""},
    ],
)
def test_invalid_config_is_permanent_without_renting(
    tmp_path: Path,
    config: dict[str, Any],
) -> None:
    provider = _Provider()
    cube = ServerCube(provider=provider, journal=_Journal(), healthy=lambda connection: True)

    with pytest.raises(CubePermanentError):
        cube.run([CubeItem(key="a")], config, context=_context(tmp_path))

    assert provider.created == []


def test_missing_token_is_permanent_without_provider(tmp_path: Path) -> None:
    cube = ServerCube(settings=_settings(tmp_path, vast_api_token=None))

    with pytest.raises(CubePermanentError, match="VAST_API_TOKEN"):
        cube.run([CubeItem(key="a")], _CONFIG, context=_context(tmp_path))


def test_flat_profile_config_and_rent_keys_are_accepted(tmp_path: Path) -> None:
    provider = _Provider()
    config = {
        "profile": "dating/profile_1",
        "gpu": "L40S",
        "image": "img",
        "max_cost": 1.0,
        "disk_space": 100,
        "gpu_ram": 32,
    }
    result = _cube(tmp_path, provider, _Journal()).run(
        [CubeItem(key="a")], config, context=_context(tmp_path)
    )
    assert result.outcomes[0].status is CubeOutcomeStatus.OK


def _ssh_instance(contract_id: str = "c1") -> dict[str, Any]:
    instance = _instance(contract_id)
    instance["ssh_host"] = "ssh4.vast.ai"
    instance["ssh_port"] = "12345"
    instance["ssh_user"] = "root"
    return instance


class _SshSession:
    """Fake rental session returning one SSH-ready server."""

    def __init__(self, connection: ServerConnection | None = None) -> None:
        self.connection = connection or ServerConnection(
            contract_id="c1",
            ip="1.2.3.4",
            port=40000,
            gpu="L40S",
            image="ghcr.io/example/comfy:1",
            ssh_host="ssh4.vast.ai",
            ssh_port=12345,
            ssh_key="/keys/c1.key",
            ssh_host_key="ssh-ed25519 AAAAC3Nza host",
        )

    def open(self) -> Any:
        return SimpleNamespace(connection=self.connection)

    def server_id_for(self, contract_id: str) -> None:
        del contract_id
        return None


def _fake_keygen(path: Path) -> SshKey:
    path.write_text("private", encoding="utf-8")
    Path(f"{path}.pub").write_text("ssh-ed25519 AAAA content-factory", encoding="utf-8")
    return SshKey(private=path, public="ssh-ed25519 AAAA content-factory")


def test_rent_creates_and_finalizes_the_per_rental_ssh_key(tmp_path: Path) -> None:
    store = SshKeyStore(tmp_path / "data" / "ssh", keygen=_fake_keygen)
    profiles: list[Any] = []
    session = _SshSession()

    def session_factory(profile: Any, settings: GeneratorSettings) -> Any:
        del settings
        profiles.append(profile)
        return session

    config = {**_CONFIG, "ssh": True}
    cube = ServerCube(
        _settings(tmp_path),
        provider=_Provider(),
        journal=_Journal(),
        session_factory=session_factory,
        key_store=store,
        healthy=lambda connection: True,
        sleep=lambda seconds: None,
    )
    result = cube.run([CubeItem(key="a")], config, context=_context(tmp_path))

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert profiles[0].ssh_public_key == "ssh-ed25519 AAAA content-factory"
    link = dict(result.outcomes[0].outputs["server"])
    assert link["ssh_host"] == "ssh4.vast.ai"
    assert link["ssh_port"] == 12345
    assert link["ssh_user"] == "root"
    assert link["ssh_key"] == str(store.path_for("c1"))
    assert link["ssh_host_key"] == "ssh-ed25519 AAAAC3Nza host"
    assert Path(link["ssh_key"]).is_file()
    assert not list(store.directory.glob("pending-*"))


def test_rent_drops_the_pending_key_when_the_rental_fails(tmp_path: Path) -> None:
    store = SshKeyStore(tmp_path / "data" / "ssh", keygen=_fake_keygen)

    def failing_factory(profile: Any, settings: GeneratorSettings) -> Any:
        del profile, settings
        raise RentError("server is gone")

    cube = ServerCube(
        _settings(tmp_path),
        provider=_Provider(),
        journal=_Journal(),
        session_factory=failing_factory,
        key_store=store,
        healthy=lambda connection: True,
        sleep=lambda seconds: None,
    )

    result = cube.run([CubeItem(key="a")], {**_CONFIG, "ssh": True}, context=_context(tmp_path))

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert not list(store.directory.glob("pending-*.key"))
    assert not list(store.directory.glob("pending-*.pub"))


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ShellTransientError("ssh-keygen не завершился вовремя"), CubeOutcomeStatus.RETRY),
        (ShellPermanentError("ssh-keygen недоступен"), CubeOutcomeStatus.FAILED),
    ],
)
def test_rent_without_a_generated_key_never_calls_the_rental(
    tmp_path: Path,
    error: Exception,
    status: CubeOutcomeStatus,
) -> None:
    def failing_keygen(path: Path) -> SshKey:
        del path
        raise error

    store = SshKeyStore(tmp_path / "data" / "ssh", keygen=failing_keygen)
    sessions: list[Any] = []

    def session_factory(profile: Any, settings: GeneratorSettings) -> Any:
        del settings
        sessions.append(profile)
        return _SshSession()

    cube = ServerCube(
        _settings(tmp_path),
        provider=_Provider(),
        journal=_Journal(),
        session_factory=session_factory,
        key_store=store,
        healthy=lambda connection: True,
        sleep=lambda seconds: None,
    )

    result = cube.run([CubeItem(key="a")], {**_CONFIG, "ssh": True}, context=_context(tmp_path))

    assert result.outcomes[0].status is status
    assert "SSH-ключ" in (result.outcomes[0].reason or "")
    assert sessions == []
    assert cube.last_session is None
    assert not list(store.directory.glob("pending-*"))


def _ssh_connection(tmp_path: Path) -> ServerConnection:
    key = tmp_path / "c1.key"
    key.write_text("private", encoding="utf-8")
    return ServerConnection(
        contract_id="c1",
        ip="1.2.3.4",
        port=40000,
        gpu="L40S",
        image="img",
        ssh_host="1.2.3.4",
        ssh_port=2222,
        ssh_key=str(key),
    )


class _Runner:
    """Capture ssh argv and return one fixed process result."""

    def __init__(
        self,
        *,
        returncode: int = 0,
        stdout: str = "",
        stderr: str = "",
        error: Exception | None = None,
    ) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.error = error
        self.calls: list[tuple[list[str], float]] = []

    def __call__(self, argv: Any, timeout: float) -> Any:
        self.calls.append((list(argv), timeout))
        if self.error is not None:
            raise self.error
        return subprocess.CompletedProcess(list(argv), self.returncode, self.stdout, self.stderr)


def test_server_shell_move_creates_the_loader_dir_and_moves_the_file(tmp_path: Path) -> None:
    runner = _Runner()
    shell = SshServerShell(run=runner)
    connection = _ssh_connection(tmp_path)

    shell.move(
        connection,
        COMFY_OUTPUT_DIR + "/h3enc_01.safetensors",
        COMFY_EMBEDDINGS_DIR + "/h3enc_01.safetensors",
    )

    assert len(runner.calls) == 1
    argv, timeout = runner.calls[0]
    assert argv[:2] == ["ssh", "-i"]
    assert connection.ssh_key in argv
    assert "2222" in argv
    assert "root@1.2.3.4" in argv
    assert (
        "mkdir -p -- /workspace/ComfyUI/models/embeddings && "
        "mv -f -- /workspace/ComfyUI/output/h3enc_01.safetensors "
        "/workspace/ComfyUI/models/embeddings/h3enc_01.safetensors"
    ) in argv[-1]
    assert timeout == 30.0


def test_server_shell_newest_lists_the_output_root(tmp_path: Path) -> None:
    runner = _Runner(stdout="/workspace/ComfyUI/output/h3enc_02.safetensors\n")
    shell = SshServerShell(run=runner)

    found = shell.newest(_ssh_connection(tmp_path), COMFY_OUTPUT_DIR, "h3enc", ".safetensors")

    assert found == "/workspace/ComfyUI/output/h3enc_02.safetensors"
    command = runner.calls[0][0][-1]
    assert "ls -1t -- /workspace/ComfyUI/output/h3enc_*.safetensors" in command
    assert "'" not in command


def test_server_shell_pins_the_expected_host_key(tmp_path: Path) -> None:
    connection = replace(
        _ssh_connection(tmp_path),
        ssh_host_key="ssh-ed25519 AAAAC3Nza content-factory",
    )
    runner = _Runner()
    shell = SshServerShell(run=runner)

    shell.run(connection, "true")
    shell.run(connection, "true")

    argv = runner.calls[0][0]
    known_hosts = Path(connection.ssh_key).with_name("known_hosts")
    assert "StrictHostKeyChecking=yes" in argv
    assert f"UserKnownHostsFile={known_hosts}" in argv
    assert "UserKnownHostsFile=/dev/null" not in argv
    assert "GlobalKnownHostsFile=/dev/null" in argv
    assert known_hosts.read_text(encoding="utf-8") == (
        "[1.2.3.4]:2222 ssh-ed25519 AAAAC3Nza content-factory\n"
    )


def test_server_shell_rejects_a_substituted_host_key(tmp_path: Path) -> None:
    connection = replace(
        _ssh_connection(tmp_path),
        ssh_host_key="ssh-ed25519 AAAAC3NzaExpected expected",
    )
    known_hosts = Path(connection.ssh_key).with_name("known_hosts")
    known_hosts.write_text(
        "[1.2.3.4]:2222 ssh-ed25519 AAAAC3NzaSubstituted substituted\n",
        encoding="utf-8",
    )
    runner = _Runner()
    shell = SshServerShell(run=runner)

    with pytest.raises(ShellPermanentError, match="host key"):
        shell.run(connection, "true")

    assert runner.calls == []
    assert "substituted" in known_hosts.read_text(encoding="utf-8")


def test_server_shell_tofu_keeps_known_hosts_for_the_next_connection(tmp_path: Path) -> None:
    connection = _ssh_connection(tmp_path)
    runner = _Runner()
    shell = SshServerShell(run=runner)
    known_hosts = Path(connection.ssh_key).with_name("known_hosts")

    shell.run(connection, "true")

    argv = runner.calls[0][0]
    assert "StrictHostKeyChecking=accept-new" in argv
    assert f"UserKnownHostsFile={known_hosts}" in argv
    assert "UserKnownHostsFile=/dev/null" not in argv

    known_hosts.write_text("[1.2.3.4]:2222 ssh-ed25519 AAAAC3Nza pinned\n", encoding="utf-8")
    shell.run(connection, "true")

    assert "StrictHostKeyChecking=yes" in runner.calls[1][0]


def test_server_shell_exists_is_false_on_a_transient_failure(tmp_path: Path) -> None:
    runner = _Runner(returncode=255, stderr="Connection reset by peer")
    shell = SshServerShell(run=runner)

    assert shell.exists(_ssh_connection(tmp_path), COMFY_INPUT_DIR + "/a.latent") is False


def test_server_shell_rejects_a_path_outside_the_comfy_roots(tmp_path: Path) -> None:
    shell = SshServerShell(run=_Runner())
    connection = _ssh_connection(tmp_path)

    with pytest.raises(ShellPermanentError, match="вне каталогов ComfyUI"):
        shell.move(connection, "/etc/passwd", COMFY_INPUT_DIR + "/passwd")
    with pytest.raises(ShellPermanentError, match="вне каталогов ComfyUI"):
        shell.exists(connection, "/workspace/ComfyUI/output/../../etc/passwd")


def test_server_shell_without_a_key_is_a_transient_config_error(tmp_path: Path) -> None:
    shell = SshServerShell(run=_Runner())
    connection = _ssh_connection(tmp_path)
    Path(connection.ssh_key).unlink()

    with pytest.raises(ShellConfigError):
        shell.run(connection, "true")


def test_server_shell_permission_denied_is_permanent(tmp_path: Path) -> None:
    runner = _Runner(returncode=1, stderr="mv: Permission denied")
    shell = SshServerShell(run=runner)

    with pytest.raises(ShellPermanentError, match="Permission denied"):
        shell.move(
            _ssh_connection(tmp_path),
            COMFY_OUTPUT_DIR + "/a",
            COMFY_INPUT_DIR + "/a",
        )


@pytest.mark.parametrize(
    "detail",
    [
        "Host key verification failed.",
        "@@@@@@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@@@@@@",
    ],
)
def test_server_shell_host_key_failure_is_permanent(tmp_path: Path, detail: str) -> None:
    runner = _Runner(returncode=255, stderr=detail)
    shell = SshServerShell(run=runner)

    with pytest.raises(ShellPermanentError):
        shell.run(_ssh_connection(tmp_path), "true")


@pytest.mark.parametrize("code", [401, 403, 404])
def test_server_shell_http_client_error_is_permanent(tmp_path: Path, code: int) -> None:
    runner = _Runner(returncode=1, stderr=f"loader: HTTP {code}")
    shell = SshServerShell(run=runner)

    with pytest.raises(ShellPermanentError):
        shell.run(_ssh_connection(tmp_path), "true")


def test_server_shell_timeout_is_transient(tmp_path: Path) -> None:
    runner = _Runner(error=subprocess.TimeoutExpired(["ssh"], 30.0))
    shell = SshServerShell(run=runner)

    with pytest.raises(ShellTransientError, match="не ответил"):
        shell.run(_ssh_connection(tmp_path), "true")


def test_server_shell_missing_binary_is_permanent(tmp_path: Path) -> None:
    runner = _Runner(error=FileNotFoundError("ssh"))
    shell = SshServerShell(run=runner)

    with pytest.raises(ShellPermanentError, match="ssh недоступен"):
        shell.run(_ssh_connection(tmp_path), "true")


def test_key_store_sweep_keeps_only_unfinished_contracts(tmp_path: Path) -> None:
    store = SshKeyStore(tmp_path / "ssh", keygen=_fake_keygen)
    keep = store.finalize(store.create(), "c1")
    drop = store.finalize(store.create(), "c2")
    pending = store.create()

    store.sweep({"c1"})

    assert Path(keep).is_file()
    assert not Path(drop).exists()
    assert not Path(pending.private).exists()
    assert not Path(f"{pending.private}.pub").exists()


_H3_CONFIG: dict[str, Any] = {
    "profile": {
        "name": "dating/h3_video",
        "gpu": "RTX 5090",
        "image": "ghcr.io/example/h3-comfy:1",
        "max_cost": 1.5,
        "retain": True,
    },
}


def test_h3_video_profile_parses_retain_and_ssh_flags() -> None:
    profile = _parse_profile(
        {
            "profile": {
                "name": "dating/h3_video",
                "gpu": "RTX 5090",
                "image": "ghcr.io/example/h3-comfy:1",
                "max_cost": 1.5,
                "ssh": True,
                "retain": True,
            }
        }
    )

    assert profile.name == "dating/h3_video"
    assert (profile.gpu, profile.image, profile.max_cost) == (
        "RTX 5090",
        "ghcr.io/example/h3-comfy:1",
        1.5,
    )
    assert profile.ssh is True
    assert profile.retain is True
    with pytest.raises(CubePermanentError):
        _parse_profile(
            {
                "profile": {
                    "name": "dating/h3_video",
                    "gpu": "RTX 5090",
                    "image": "ghcr.io/example/h3-comfy:1",
                    "max_cost": 1.5,
                    "retain": "yes",
                }
            }
        )


def test_retained_lease_survives_steps_and_retry_until_download(tmp_path: Path) -> None:
    provider = _Provider()
    journal = _Journal()
    tracker = PassServerTracker(provider=provider)
    context = CubeContext(
        data_dir=tmp_path / "data",
        work_dir=tmp_path / "work",
        servers=tracker,
    )

    first = _cube(tmp_path, provider, journal).run([CubeItem(key="a")], _H3_CONFIG, context=context)

    assert first.outcomes[0].status is CubeOutcomeStatus.OK
    link = dict(first.outcomes[0].outputs["server"])
    assert link["retain"] is True
    tracker.destroy_all()
    assert provider.destroyed == []
    assert tracker.lease.retained() == ("c1",)

    retry = _cube(tmp_path, provider, journal).run(
        [CubeItem(key="a", inputs={"server": link})],
        _H3_CONFIG,
        context=context,
    )

    assert retry.outcomes[0].status is CubeOutcomeStatus.OK
    assert len(provider.created) == 1
    tracker.destroy_all()
    assert provider.destroyed == []
    assert tracker.lease.release("c1", reason="выходы скачаны") is True
    assert provider.destroyed == ["c1"]
    assert tracker.lease.retained() == ()
