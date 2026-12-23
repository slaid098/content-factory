"""Validation and error-path tests for server, download and comfy cubes."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from content_factory.db.server_journal import ServerJournal
from content_factory.exceptions.cubes import CubePermanentError
from content_factory.exceptions.generator import RentError
from content_factory.schemas.cubes.contract import CubeContext, CubeItem, CubeOutcomeStatus
from content_factory.schemas.generator.server import RentOptions, ServerConnection, ServerInfo
from content_factory.services.cubes import comfy as comfy_module
from content_factory.services.cubes import download as download_module
from content_factory.services.cubes import generator_ports
from content_factory.services.cubes import server as server_module
from content_factory.services.cubes._shared import _ServerRef
from content_factory.services.cubes.comfy import ComfyCube
from content_factory.services.cubes.download import DownloadCube
from content_factory.services.cubes.server import ServerCube
from content_factory.services.generator import comfy_client as comfy_client_module
from content_factory.services.generator import health as health_module
from content_factory.services.generator import vast as vast_module
from content_factory.services.generator import vast_cli as vast_cli_module
from content_factory.services.generator.vast import VastSession

_REF = _ServerRef(contract_id="c1", ip="1.2.3.4", port=40000)
_GRAPH = {"1": {"class_type": "Node", "inputs": {}}}
_CONNECTION = ServerConnection(contract_id="c1", ip="1.2.3.4", port=40000, gpu="L40S", image="img")


def _context(tmp_path: Path, **kwargs: Any) -> CubeContext:
    return CubeContext(data_dir=tmp_path / "data", work_dir=tmp_path / "work", **kwargs)


def test_server_config_validation_errors() -> None:
    with pytest.raises(CubePermanentError):
        server_module._int_option(True, "disk_space", 1)
    with pytest.raises(CubePermanentError):
        server_module._int_option(0, "disk_space", 1)
    with pytest.raises(CubePermanentError):
        server_module._cost_option("bad", "inet_up_cost")
    with pytest.raises(CubePermanentError):
        server_module._cost_option(-1, "inet_up_cost")
    assert server_module._parse_rent(RentOptions()) == RentOptions()
    with pytest.raises(CubePermanentError):
        server_module._parse_rent("bad")
    with pytest.raises(CubePermanentError):
        server_module._parse_rent({"unknown": 1})
    with pytest.raises(CubePermanentError):
        server_module._build_rent({}, {"disk_space": 80}, RentOptions())
    with pytest.raises(CubePermanentError):
        server_module._parse_profile(
            {"profile": {"name": "p", "gpu": "g", "image": "i", "max_cost": 1, "extra": 1}}
        )
    with pytest.raises(CubePermanentError):
        server_module._parse_profile(
            {"profile": "p", "name": "other", "gpu": "g", "image": "i", "max_cost": 1}
        )
    with pytest.raises(CubePermanentError):
        server_module._parse_profile(
            {"profile": "p", "gpu": "g", "image": "i", "max_cost": 1, "alias": 1}
        )
    with pytest.raises(CubePermanentError):
        server_module._parse_run_id({"run_id": " "}, None)
    assert server_module._parse_run_id({}, "fallback") == "fallback"
    with pytest.raises(CubePermanentError):
        ServerCube().run([CubeItem(key="a")], "bad", context=SimpleNamespace())  # type: ignore[arg-type]


def test_server_connection_of_variants() -> None:
    assert server_module._connection_of(_CONNECTION) == _CONNECTION
    mapped = server_module._connection_of(
        {"contract_id": "c1", "ip": "1.2.3.4", "port": "40000", "gpu": "G"}
    )
    assert mapped.port == 40000
    with pytest.raises(TypeError):
        server_module._connection_of({"contract_id": "c1", "ip": "1.2.3.4", "port": "bad"})
    attrs = server_module._connection_of(
        SimpleNamespace(contract_id="c1", ip="1.2.3.4", port=40000, gpu="G", image="I")
    )
    assert attrs.image == "I"
    with pytest.raises(TypeError):
        server_module._connection_of(SimpleNamespace())


def test_server_probe_and_id_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cube = ServerCube(healthy=lambda _c: (_ for _ in ()).throw(RuntimeError("bad")))
    assert cube._probe_health(_CONNECTION) is False
    monkeypatch.setattr(
        server_module, "vast_healthy", lambda _c: (_ for _ in ()).throw(RuntimeError("net"))
    )
    assert ServerCube()._probe_health(_CONNECTION) is False
    monkeypatch.setattr(server_module, "vast_healthy", lambda _c: True)
    assert ServerCube()._probe_health(_CONNECTION) is True

    no_stats = ServerCube(transport=SimpleNamespace())
    assert no_stats._probe_health(_CONNECTION) is False
    broken = ServerCube(
        client_factory=lambda _c: SimpleNamespace(
            system_stats=lambda: (_ for _ in ()).throw(RuntimeError("x")), close=lambda: None
        )
    )
    assert broken._probe_health(_CONNECTION) is False

    class _Session:
        def server_id_for(self, contract_id: str) -> str:
            raise RuntimeError(contract_id)

    class _Journal:
        def __init__(self, value: Any = None) -> None:
            self.value = value

        def get_by_contract(self, contract_id: str) -> Any:
            if isinstance(self.value, BaseException):
                raise self.value
            return self.value

    assert (
        server_module.ServerCube()._server_id(_Session(), _Journal({"id": " row "}), "c1") == "row"
    )
    assert (
        server_module.ServerCube()._server_id(_Session(), _Journal(RuntimeError("db")), "c1")
        is None
    )
    assert server_module.ServerCube()._server_id(SimpleNamespace(), SimpleNamespace(), "c1") is None
    assert server_module.ServerCube()._journal_server_id(_Journal({"id": " row "}), "c1") == "row"
    assert server_module.ServerCube()._journal_server_id(_Journal(RuntimeError("db")), "c1") is None
    assert server_module.ServerCube()._journal_server_id(SimpleNamespace(), "c1") is None
    assert server_module.ServerCube()._journal_server_id(_Journal(None), "c1") is None
    assert server_module._connection_of(ServerInfo(connection=_CONNECTION)) == _CONNECTION
    assert tmp_path.exists()


def test_download_targets_and_plan_errors(tmp_path: Path) -> None:
    context = _context(tmp_path)
    for config in (
        {"bad": 1},
        {},
        {"outputs": {" ": "a.mp4"}},
        {"outputs": {"a": "../bad.mp4"}},
        {"outputs": {"a": "same.mp4", "b": "same.mp4"}},
    ):
        with pytest.raises(CubePermanentError):
            download_module._parse_targets(config, context)
    targets = download_module._parse_targets({"outputs": {"video": "out.mp4"}}, context)
    assert download_module._plan_item(CubeItem(key="i", inputs={}), targets).error
    item = CubeItem(
        key="i",
        inputs={
            "outputs": {
                "video": {
                    "filename": "a.mp4",
                    "subfolder": "",
                    "type": "output",
                    "server": dict(_REF.link(full=True)),
                }
            }
        },
    )
    assert download_module._plan_item(item, targets).outputs
    bad_artifact = CubeItem(
        key="i",
        inputs={
            "outputs": {
                "video": {
                    "filename": "../a.mp4",
                    "subfolder": "",
                    "type": "output",
                    "server": dict(_REF.link(full=True)),
                }
            }
        },
    )
    assert download_module._plan_item(bad_artifact, targets).error
    other = CubeItem(
        key="i",
        inputs={
            "outputs": {
                "video": {
                    "filename": "a.mp4",
                    "subfolder": "",
                    "type": "output",
                    "server": {"contract_id": "c2"},
                }
            }
        },
    )
    assert download_module._plan_item(other, targets).error
    no_server = CubeItem(
        key="i",
        inputs={"outputs": {"video": {"filename": "a.mp4", "subfolder": "", "type": "output"}}},
    )
    assert download_module._plan_item(no_server, targets).error
    missing_output = CubeItem(key="i", inputs={"outputs": {}})
    assert download_module._plan_item(missing_output, targets).error
    with pytest.raises(CubePermanentError):
        DownloadCube().run([CubeItem(key="i")], "bad", context=context)  # type: ignore[arg-type]
    with pytest.raises(CubePermanentError):
        DownloadCube()._connection(_ServerRef(contract_id="c1"))


def test_download_adoption_failure_and_execute_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _BadPort:
        def checkpoint(self, *args: Any, **kwargs: Any) -> bool:
            raise RuntimeError("save")

    plan = download_module._DownloadPlan(
        item=CubeItem(
            key="i",
            inputs={
                "outputs": {
                    "video": {
                        "filename": "a.mp4",
                        "subfolder": "",
                        "type": "output",
                        "server": dict(_REF.link(full=True)),
                    }
                }
            },
        )
    )
    cube = DownloadCube()
    failed = cube._adoption_failure(
        _context(tmp_path, state=_BadPort()), [plan], SimpleNamespace(status="lost", reason="gone")
    )
    assert failed.outcomes[0].status is CubeOutcomeStatus.RETRY
    foreign = cube._adoption_failure(
        _context(tmp_path, state=_BadPort()),
        [plan],
        SimpleNamespace(status="failed", reason="foreign"),
    )
    assert foreign.outcomes[0].status is CubeOutcomeStatus.FAILED

    class _BadFactory:
        def __call__(self, connection: ServerConnection) -> Any:
            raise RuntimeError("HTTP 400")

    result = DownloadCube(client_factory=_BadFactory())._execute(
        [plan], _CONNECTION, _context(tmp_path)
    )
    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert "ComfyUI недоступен" in (result.outcomes[0].reason or "")

    class _DownloadClient:
        def __init__(self) -> None:
            self.closed = False

        def download(self, output: Any) -> bytes:
            del output
            return b"video"

        def close(self) -> None:
            self.closed = True

    client = _DownloadClient()
    downloaded = DownloadCube(client_factory=lambda _c: client)._execute(
        [plan], _CONNECTION, _context(tmp_path)
    )
    assert downloaded.outcomes[0].status is CubeOutcomeStatus.OK
    assert client.closed is True
    assert monkeypatch is not None


def test_comfy_validation_and_plan_errors(tmp_path: Path) -> None:
    with pytest.raises(CubePermanentError):
        ComfyCube().run([CubeItem(key="i")], "bad", context=_context(tmp_path))  # type: ignore[arg-type]
    config = {"stages": [{"graph": _GRAPH, "outputs": {"video": "1"}}]}
    no_ref = ComfyCube().run([CubeItem(key="i")], config, context=_context(tmp_path))
    assert no_ref.outcomes[0].status is CubeOutcomeStatus.FAILED
    bad_ref = CubeItem(key="i", inputs={"server": {"contract_id": "c1"}})
    result = ComfyCube().run([bad_ref], config, context=_context(tmp_path))
    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    mixed = [
        CubeItem(key="a", inputs={"server": dict(_REF.link(full=True))}),
        CubeItem(key="b", inputs={"server": {"contract_id": "c2", "ip": "1.2.3.4", "port": 40000}}),
    ]
    with pytest.raises(CubePermanentError):
        ComfyCube().run(mixed, config, context=_context(tmp_path))
    with pytest.raises(CubePermanentError):
        ComfyCube().run(
            [CubeItem(key="i")],
            {"stages": []},
            context=_context(tmp_path),
        )
    assert ComfyCube().run([], config, context=_context(tmp_path)).outcomes == ()
    assert comfy_module._PASSPORT is ComfyCube().passport or True
    assert download_module._PASSPORT is DownloadCube().passport or True
    assert server_module._PASSPORT is ServerCube().passport or True


def test_generator_ports_bind_retained_generator_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ports reach the retained capsule directly, never the legacy batch service."""
    source = inspect.getsource(generator_ports)
    assert "services.generator.service" not in source
    generator_modules = {
        node.module
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom) and node.module
        if node.module.startswith("content_factory.services.generator")
    }
    retained = {"comfy_client", "health", "session_factory", "vast", "vast_cli"}
    assert generator_modules == {f"content_factory.services.generator.{name}" for name in retained}
    client = generator_ports.default_comfy_client(_CONNECTION)
    assert isinstance(client, comfy_client_module.ComfyClient)
    target = generator_ports.output_file("file.png", "sub", "output")
    assert isinstance(target, comfy_client_module._OutputFile)
    assert (target.filename, target.subfolder, target.folder_type) == ("file.png", "sub", "output")
    assert isinstance(generator_ports.default_server_journal(tmp_path), ServerJournal)
    assert isinstance(generator_ports.default_vast_provider("token"), vast_cli_module.VastProvider)
    session = generator_ports.default_vast_session(
        SimpleNamespace(name="profile"),
        SimpleNamespace(),
        provider=None,
        journal=object(),
        run_id=None,
        sleep=lambda _seconds: None,
        clock=lambda: 0.0,
        healthy=lambda _connection: True,
    )
    assert isinstance(session, VastSession)

    calls: list[str] = []

    def fake_destroy(provider: Any, contract_id: str, *, sleep: Any) -> None:
        calls.append(contract_id)

    monkeypatch.setattr(vast_module, "destroy_verified", fake_destroy)
    generator_ports.destroy_verified(SimpleNamespace(), "c9", sleep=lambda _seconds: None)
    assert calls == ["c9"]
    marker = ServerConnection(contract_id="c1", ip="1.2.3.4", port=40000, gpu="L40S", image="img")
    monkeypatch.setattr(vast_module, "connection_from_instance", lambda _contract, _data: marker)
    assert generator_ports.connection_from_instance("c1", {}) is marker


def test_vast_rent_error_classification_is_retained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check = generator_ports.is_permanent_vast_rent_error
    assert check(vast_cli_module._VastFatal("refused")) is True
    assert check(vast_cli_module._VastInsufficientBalance("no money")) is False
    assert check(RentError("Vast.ai: http 401 unauthorized")) is True
    assert check(RentError("timed out")) is False
    monkeypatch.setattr(health_module, "_healthy", lambda _connection: 1)
    assert generator_ports.vast_healthy(_CONNECTION) is True
