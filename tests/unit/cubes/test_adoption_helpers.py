"""Unit tests of adoption, ownership and provider journal resolution."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from content_factory.config.settings import GeneratorSettings
from content_factory.exceptions.errors import ConfigError
from content_factory.exceptions.generator import RentError
from content_factory.schemas.cubes.contract import CubeContext
from content_factory.services.cubes import adoption, ownership, server
from content_factory.services.cubes._shared import _OWN_LABEL, _ServerRef
from content_factory.services.cubes.server_tracker import PassServerTracker

_REF = _ServerRef(contract_id="c1", ip="1.2.3.4", port=40000)


class _OwnProvider:
    def __init__(self, instance: Any = "own") -> None:
        self.instance = instance
        self.calls = 0

    def show_instance(self, contract_id: str) -> Any:
        self.calls += 1
        if self.instance == "own":
            return {
                "id": contract_id,
                "label": _OWN_LABEL,
                "public_ipaddr": "1.2.3.4",
                "ports": {"8188/tcp": [{"HostPort": "40000"}]},
            }
        if self.instance == "gone":
            raise RentError(f"Instance {contract_id} not found")
        if self.instance == "vanish":
            if self.calls > 1:
                return None
            return {
                "id": contract_id,
                "label": _OWN_LABEL,
                "public_ipaddr": "1.2.3.4",
                "ports": {"8188/tcp": [{"HostPort": "40000"}]},
            }
        if self.instance == "foreign":
            return {"id": contract_id, "label": "partner"}
        return self.instance


class _RowJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    def get_by_contract(self, contract_id: str) -> Any:
        return {"id": "row-1"} if contract_id == "c1" else None

    def ready(self, server_id: str, connection: Any, cost: float | None) -> None:
        del connection, cost
        self.events.append(("ready", server_id))

    def lost_by_contract(self, contract_id: str, error: str | None = None) -> None:
        self.events.append(("lost", (contract_id, error)))

    def destroying(self, server_id: str, error: str | None = None) -> None:
        self.events.append(("destroying", (server_id, error)))

    def destroyed(self, server_id: str) -> None:
        self.events.append(("destroyed", server_id))


def _context(tmp_path: Path, tracker: Any = None) -> CubeContext:
    return CubeContext(data_dir=tmp_path / "data", work_dir=tmp_path / "work", servers=tracker)


def _settings(tmp_path: Path, token: str | None = "token") -> GeneratorSettings:
    return GeneratorSettings(
        output_dir=tmp_path / "out",
        vast_api_token=token,
        server_ready_timeout=60,
        comfy_health_timeout=10,
    )


def test_probe_ref_health_handles_bad_ref_missing_stats_error_and_close() -> None:
    assert (
        adoption.probe_ref_health(
            _ServerRef(contract_id="c1"), transport=object(), client=None, client_factory=None
        )
        is False
    )
    assert (
        adoption.probe_ref_health(
            _REF, transport=SimpleNamespace(), client=None, client_factory=None
        )
        is True
    )

    class _BrokenStats:
        def __init__(self) -> None:
            self.closed = 0

        def system_stats(self) -> Any:
            raise RuntimeError("down")

        def close(self) -> None:
            self.closed += 1

    broken = _BrokenStats()
    assert (
        adoption.probe_ref_health(
            _REF, transport=None, client=None, client_factory=lambda _c: broken
        )
        is False
    )
    assert broken.closed == 1

    class _OkStats:
        def system_stats(self) -> dict[str, Any]:
            return {"system": {}}

    assert (
        adoption.probe_ref_health(_REF, transport=None, client=_OkStats(), client_factory=None)
        is True
    )


def test_adopt_server_without_tracker_and_with_validated_tracked_link(tmp_path: Path) -> None:
    result = adoption.adopt_server(_context(tmp_path), _REF)
    assert result.status == "ok"
    assert result.link == {
        "contract_id": "c1",
        "ip": "1.2.3.4",
        "port": 40000,
        "gpu": "",
        "image": "",
    }

    tracker = PassServerTracker()
    tracker.record_link(_REF.link(full=True), server_id="row-1", provider=_OwnProvider())
    again = adoption.adopt_server(_context(tmp_path, tracker), _REF)
    assert again.status == "ok"
    assert again.server_id == "row-1"
    assert again.provider is not None


def test_adopt_server_without_provider_retries_and_blocks(tmp_path: Path) -> None:
    tracker = PassServerTracker()
    result = adoption.adopt_server(
        _context(tmp_path, tracker),
        _REF,
        settings=_settings(tmp_path, token=None),
        block_on_fail=False,
    )
    assert result.status == "retry"
    assert "провайдер" in result.reason
    assert tracker.rent_allowed("dating/profile_1") is True
    blocked = PassServerTracker()
    lost = adoption.adopt_server(
        _context(tmp_path, blocked),
        _REF,
        provider=_OwnProvider("gone"),
        journal=_RowJournal(),
        block_on_fail=True,
    )
    assert lost.status == "lost"
    assert blocked.rent_allowed("dating/profile_1") is False


@pytest.mark.parametrize(
    ("instance", "status"),
    [("gone", "lost"), ("foreign", "failed"), (RuntimeError("net"), "retry")],
)
def test_adopt_server_maps_owner_check_outcomes(tmp_path: Path, instance: Any, status: str) -> None:
    tracker = PassServerTracker()
    journal = _RowJournal()
    provider = _OwnProvider(instance)
    result = adoption.adopt_server(
        _context(tmp_path, tracker),
        _REF,
        provider=provider,
        journal=journal,
        block_on_fail=False,
    )
    assert result.status == status


def test_adopt_server_health_failure_retries_and_marks_gone_lost(tmp_path: Path) -> None:
    tracker = PassServerTracker()
    journal = _RowJournal()
    result = adoption.adopt_server(
        _context(tmp_path, tracker),
        _REF,
        provider=_OwnProvider(),
        journal=journal,
        health=lambda _ref: (_ for _ in ()).throw(RuntimeError("down")),
        block_on_fail=False,
    )
    assert result.status == "retry"
    assert tracker.current_ref() is None
    entry = tracker._tracked("c1")
    assert entry is not None and entry.validated is False

    tracker2 = PassServerTracker()
    gone = adoption.adopt_server(
        _context(tmp_path, tracker2),
        _REF,
        provider=_OwnProvider("vanish"),
        journal=_RowJournal(),
        health=lambda _ref: False,
        block_on_fail=False,
    )
    assert gone.status == "lost"
    assert tracker2.rent_allowed("dating/profile_1") is False
    blocked = PassServerTracker()
    unhealthy = adoption.adopt_server(
        _context(tmp_path, blocked),
        _REF,
        provider=_OwnProvider(),
        journal=_RowJournal(),
        health=lambda _ref: False,
        block_on_fail=True,
    )
    assert unhealthy.status == "retry"
    assert blocked.rent_allowed("dating/profile_1") is False


def test_adopt_server_accepts_healthy_own_instance_and_marks_journal_ready(tmp_path: Path) -> None:
    tracker = PassServerTracker()
    journal = _RowJournal()
    ref = _ServerRef(contract_id="c1")
    result = adoption.adopt_server(
        _context(tmp_path, tracker),
        ref,
        provider=_OwnProvider(),
        journal=journal,
        health=lambda _ref: True,
    )
    assert result.status == "ok"
    assert result.server_id == "row-1"
    assert journal.events == [("ready", "row-1")]
    assert tracker.current_ref() is not None


def test_adoption_helpers_degrade_best_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _BrokenTracker:
        def _tracked(self, contract_id: str) -> Any:
            raise RuntimeError(contract_id)

        def provider_for(self, contract_id: str) -> Any:
            raise RuntimeError(contract_id)

        def journal_for(self, contract_id: str) -> Any:
            raise RuntimeError(contract_id)

    context = _context(tmp_path, _BrokenTracker())  # type: ignore[arg-type]
    assert adoption._tracked(context, "c1") is None
    assert adoption.resolve_default_provider(_settings(tmp_path, None)) is None
    assert adoption._journal_row_id(None, "c1") is None
    assert adoption._journal_row_id(SimpleNamespace(), "c1") is None
    assert (
        adoption._journal_row_id(SimpleNamespace(get_by_contract=lambda _c: {"id": " x "}), "c1")
        == "x"
    )
    assert (
        adoption._journal_row_id(
            SimpleNamespace(get_by_contract=lambda _c: (_ for _ in ()).throw(RuntimeError("x"))),
            "c1",
        )
        is None
    )
    assert adoption._tracked(context, "c1") is None
    assert adoption._tracked(_context(tmp_path, SimpleNamespace()), "c1") is None
    assert adoption._provider_for(context, "c1", _settings(tmp_path, None)) is None
    raise_error = adoption._healthy(lambda _r: (_ for _ in ()).throw(RuntimeError("x")), _REF)
    assert raise_error is False
    ref = _ServerRef(contract_id="c1")
    filled, server_id, _link = adoption._prepared_link(ref, None, None)
    assert filled == ref and server_id is None

    class _BadJournal:
        def get_by_contract(self, contract_id: str) -> Any:
            raise RuntimeError(contract_id)

        def lost_by_contract(self, *args: Any) -> None:
            raise RuntimeError("lost")

        def ready(self, *args: Any) -> None:
            raise RuntimeError("ready")

    assert adoption._journal_row_id(_BadJournal(), "c1") is None
    adoption._mark_journal_lost(_BadJournal(), "c1", "x")
    adoption._mark_journal_lost(SimpleNamespace(), "c1", "x")
    adoption._mark_journal_lost(None, "c1", "x")
    adoption._journal_ready(_BadJournal(), "row-1", _REF)
    adoption._journal_ready(None, "row-1", _REF)
    adoption._journal_ready(_BadJournal(), None, _REF)
    adoption._journal_ready(_BadJournal(), "row-1", _ServerRef(contract_id="c1"))

    monkeypatch.setattr(
        adoption, "load_generator_settings", lambda: (_ for _ in ()).throw(ConfigError("bad"))
    )
    assert adoption.resolve_default_provider() is None
    monkeypatch.setattr(
        adoption.generator_ports,
        "default_vast_provider",
        lambda token: (_ for _ in ()).throw(RuntimeError(token)),
    )
    assert adoption.resolve_default_provider(_settings(tmp_path)) is None
    monkeypatch.setattr(
        adoption.generator_ports,
        "default_server_journal",
        lambda data_dir: (_ for _ in ()).throw(RuntimeError("j")),
    )
    assert adoption.resolve_default_journal(tmp_path) is None
    assert adoption._journal_for(context, "c1", object()) is None
    assert (
        adoption._link_payload(_ServerRef(contract_id="c1", server_id="row-1"))["server_id"]
        == "row-1"
    )
    with pytest.raises(adoption._ArtifactError):
        adoption.parse_link(None)


def test_adoption_provider_and_journal_factories_honour_server_patches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = object()
    monkeypatch.setattr(
        server, "default_vast_provider", lambda token: marker if token == "token" else None
    )
    monkeypatch.setattr(server, "default_server_journal", lambda data_dir: ("journal", data_dir))
    assert adoption.resolve_default_provider(_settings(tmp_path)) is marker
    assert adoption.resolve_default_journal(tmp_path) == ("journal", tmp_path)
    assert adoption._journal_for(_context(tmp_path, SimpleNamespace()), "c1", None) is None
    result = adoption._journal_for(_context(tmp_path, SimpleNamespace()), "c1", marker)
    assert isinstance(result, tuple)
    assert (
        adoption._provider_for(
            _context(tmp_path, SimpleNamespace()), "c1", _settings(tmp_path, None)
        )
        is None
    )


def test_ownership_owner_error_and_check_owner_variants() -> None:
    assert ownership.is_gone_error(RuntimeError("Instance NOT FOUND")) is True
    assert ownership.owner_error(_REF, RentError("gone not found"))[0] == "lost"
    assert ownership.owner_error(_REF, RentError("HTTP 401 unauthorized"))[0] == "permanent"
    assert ownership.owner_error(_REF, RentError("temporary"))[0] == "transient"

    class _Show:
        def __init__(self, result: Any) -> None:
            self.result = result

        def show_instance(self, contract_id: str) -> Any:
            del contract_id
            if isinstance(self.result, BaseException):
                raise self.result
            return self.result

    assert ownership.check_owner(_Show(RuntimeError("net")), _REF)[0] == "transient"
    assert ownership.check_owner(_Show(None), _REF)[0] == "lost"
    assert ownership.check_owner(_Show("bad"), _REF)[0] == "transient"
    assert ownership.check_owner(_Show({"label": "other"}), _REF)[0] == "foreign"
    assert ownership.check_owner(SimpleNamespace(), _REF)[0] == "foreign"

    class _List:
        def __init__(self, result: Any) -> None:
            self.result = result

        def list_instances(self) -> Any:
            if isinstance(self.result, BaseException):
                raise self.result
            return self.result

    assert ownership.check_owner(_List(RentError("not found")), _REF)[0] == "lost"
    assert ownership.check_owner(_List(RuntimeError("net")), _REF)[0] == "transient"
    assert ownership.check_owner(_List([{"id": "c1", "label": _OWN_LABEL}]), _REF)[0] == "ok"
    assert ownership.check_owner(_List([]), _REF)[0] == "lost"


def test_fill_link_preserves_the_ssh_access_of_the_reference() -> None:
    ref = _ServerRef(
        contract_id="c1",
        ip="1.2.3.4",
        port=40000,
        ssh_host="ssh4.vast.ai",
        ssh_port=1111,
        ssh_user="root",
        ssh_key="/data/ssh/c1.key",
        ssh_host_key="ssh-ed25519 AAAAC3Nza pinned",
    )
    instance = {
        "id": "c1",
        "label": _OWN_LABEL,
        "public_ipaddr": "5.6.7.8",
        "ports": {
            "8188/tcp": [{"HostPort": "40001"}],
            "22/tcp": [{"HostPort": "2222"}],
        },
        "gpu_name": "L40S",
        "image_uuid": "img",
        "ssh_host_key": "ssh-ed25519 AAAAC3Nza provider",
    }

    filled = adoption._fill_link(ref, instance)

    assert filled.ip == "5.6.7.8" and filled.port == 40001
    assert filled.ssh_host == "5.6.7.8" and filled.ssh_port == 2222
    assert filled.ssh_user == "root"
    assert filled.ssh_key == "/data/ssh/c1.key"
    assert filled.ssh_host_key == "ssh-ed25519 AAAAC3Nza provider"

    kept = adoption._fill_link(
        ref,
        {
            "public_ipaddr": "5.6.7.8",
            "ports": {"8188/tcp": [{"HostPort": "40001"}]},
        },
    )
    assert kept.ssh_host == "ssh4.vast.ai" and kept.ssh_port == 1111
    assert kept.ssh_user == "root"
    assert kept.ssh_key == "/data/ssh/c1.key"
    assert kept.ssh_host_key == "ssh-ed25519 AAAAC3Nza pinned"


def test_ownership_fill_lookup_and_instance_label(monkeypatch: pytest.MonkeyPatch) -> None:
    foreign = _ServerRef(contract_id="c1", label="partner")
    assert ownership.check_instance_label(foreign, {"label": _OWN_LABEL})[0] == "foreign"
    assert ownership.check_instance_label(_REF, {"label": _OWN_LABEL})[0] == "ok"

    fallback = ownership.fill_from_instance(
        _REF,
        {
            "ip": "5.6.7.8",
            "port": "40001",
            "gpu_name": "L40S",
            "image_uuid": "img",
            "journal_id": " j1 ",
        },
    )
    assert fallback.ip == "5.6.7.8" and fallback.port == 40001
    assert fallback.gpu == "L40S" and fallback.image == "img" and fallback.server_id == "j1"
    assert ownership.fill_from_instance(_REF, {"ip": " ", "port": True}).port is None
    assert ownership.lookup_gone(SimpleNamespace(), "c1") is False
    monkeypatch.setattr(
        ownership.generator_ports,
        "connection_from_instance",
        lambda _c, _s: (_ for _ in ()).throw(RuntimeError("x")),
    )
    assert ownership.fill_from_instance(_REF, {}).port is None
    monkeypatch.setattr(
        ownership.generator_ports,
        "connection_from_instance",
        lambda _c, _s: SimpleNamespace(ip="1.2.3.4", port=40000, gpu="Unknown", image="img"),
    )
    assert ownership.fill_from_instance(_REF, {"gpu_name": "L40S"}).gpu == "L40S"
    monkeypatch.setattr(
        ownership.generator_ports,
        "is_permanent_vast_rent_error",
        lambda _e: (_ for _ in ()).throw(RuntimeError("x")),
    )
    assert ownership.owner_error(_REF, RentError("temporary"))[0] == "transient"
    listing = SimpleNamespace(list_instances=lambda: [{"id": "other", "label": _OWN_LABEL}, "bad"])
    assert ownership.check_owner(listing, _REF)[0] == "lost"
    assert ownership.lookup_gone(SimpleNamespace(show_instance=lambda _c: None), "c1") is True
    assert (
        ownership.lookup_gone(
            SimpleNamespace(
                show_instance=lambda _c: (_ for _ in ()).throw(RentError("gone not found"))
            ),
            "c1",
        )
        is True
    )
    assert (
        ownership.lookup_gone(
            SimpleNamespace(show_instance=lambda _c: (_ for _ in ()).throw(RuntimeError("net"))),
            "c1",
        )
        is False
    )
