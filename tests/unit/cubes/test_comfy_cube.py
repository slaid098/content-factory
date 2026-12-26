"""Hermetic tests of the multi-stage ComfyUI cube."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.exceptions.generator import ComfyError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcomeStatus,
)
from content_factory.schemas.generator.server import ServerConnection
from content_factory.services.cubes.comfy import ComfyCube
from content_factory.services.cubes.server_tracker import PassServerTracker

_SERVER = {
    "contract_id": "c1",
    "ip": "1.2.3.4",
    "port": 40000,
    "gpu": "L40S",
    "image": "img",
}
_SERVER_LINK = {"contract_id": "c1", "ip": "1.2.3.4", "port": 40000}


def _graph(node: str) -> dict[str, Any]:
    return {
        node: {
            "class_type": "TestNode",
            "inputs": {"value": node},
        }
    }


def _stage(node: str, output_name: str, *, file: dict[str, Any] | None = None) -> dict[str, Any]:
    del file
    return {
        "graph": _graph(node),
        "outputs": {output_name: node},
    }


def _config(*stages: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"stages": list(stages), **extra}


def _item(key: str = "a", server: Any = None) -> CubeItem:
    return CubeItem(key=key, inputs={"server": _SERVER if server is None else server})


def _context(tmp_path: Path) -> CubeContext:
    return CubeContext(data_dir=tmp_path / "data", work_dir=tmp_path / "work")


class _RewindPort:
    """State port recording the rewind of the completed server step."""

    def __init__(self) -> None:
        self.rewound: list[tuple[str, str]] = []

    def checkpoint(
        self,
        item_key: str,
        state: dict[str, Any],
        *,
        reason: str,
        event: str = "state",
        data: dict[str, Any] | None = None,
    ) -> bool:
        del item_key, state, reason, event, data
        return True

    def rewind_contract(self, contract_id: str, *, reason: str) -> int:
        self.rewound.append((contract_id, reason))
        return 1


class _Client:
    def __init__(
        self,
        histories: list[Any] | None = None,
        *,
        submit_errors: list[Exception] | None = None,
        history_errors: list[Exception] | None = None,
        stats_errors: list[Exception] | None = None,
    ) -> None:
        self.histories = list(histories or [])
        self.submit_errors = list(submit_errors or [])
        self.history_errors = list(history_errors or [])
        self.stats_errors = list(stats_errors or [])
        self.submitted: list[dict[str, Any]] = []
        self.history_calls = 0
        self.stats_calls = 0
        self.closed = False

    def submit(self, graph: dict[str, Any]) -> str:
        if self.submit_errors:
            raise self.submit_errors.pop(0)
        self.submitted.append(graph)
        return f"p{len(self.submitted)}"

    def history(self, prompt_id: str) -> Any:
        del prompt_id
        self.history_calls += 1
        if self.history_errors:
            raise self.history_errors.pop(0)
        if not self.histories:
            return None
        value = self.histories.pop(0)
        if callable(value):
            return value()
        return value

    def system_stats(self) -> dict[str, Any]:
        self.stats_calls += 1
        if self.stats_errors:
            raise self.stats_errors.pop(0)
        return {"system": {}}

    def close(self) -> None:
        self.closed = True


class _HangingClient(_Client):
    def queue(self) -> dict[str, Any]:
        return {"queue_running": [[0, "p1"]]}


def _history(node: str, file: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "outputs": {
            node: {
                "gifs": [
                    file
                    or {
                        "filename": "out.mp4",
                        "subfolder": "sub",
                        "type": "output",
                    }
                ]
            }
        }
    }


def test_multistage_runs_sequentially_and_returns_declared_outputs(tmp_path: Path) -> None:
    client = _Client(
        histories=[
            _history("2", {"filename": "stage1.mp4", "subfolder": "", "type": "output"}),
            _history("8", {"filename": "stage2.png", "subfolder": "img", "type": "output"}),
        ]
    )
    config = _config(
        _stage("2", "video"),
        _stage("8", "image"),
    )

    result = ComfyCube(transport=client).run([_item()], config, context=_context(tmp_path))

    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    assert outcome.reason is None
    assert [list(graph) for graph in client.submitted] == [["2"], ["8"]]
    assert outcome.outputs == {
        "outputs": {
            "video": {
                "filename": "stage1.mp4",
                "subfolder": "",
                "type": "output",
                "server": _SERVER_LINK,
            },
            "image": {
                "filename": "stage2.png",
                "subfolder": "img",
                "type": "output",
                "server": _SERVER_LINK,
            },
        }
    }


def test_multiple_items_run_all_stages_in_order(tmp_path: Path) -> None:
    histories = [_history("1"), _history("2"), _history("1"), _history("2")]
    client = _Client(histories=histories)
    config = _config(_stage("1", "a"), _stage("2", "b"))
    items = [_item("first"), _item("second")]

    result = ComfyCube(transport=client).run(items, config, context=_context(tmp_path))

    assert [outcome.status for outcome in result.outcomes] == [CubeOutcomeStatus.OK] * 2
    assert [list(graph) for graph in client.submitted] == [["1"], ["2"], ["1"], ["2"]]
    assert all(dict(o.outputs["outputs"]) for o in result.outcomes)


def test_extract_uses_first_file_of_any_media_key_and_defaults_missing_fields(
    tmp_path: Path,
) -> None:
    history = {
        "outputs": {
            "n1": {"images": [{"filename": "frame.png", "subfolder": "", "type": "output"}]},
            "n2": {"videos": [{"filename": "clip.mp4"}], "gifs": []},
        }
    }
    client = _Client(histories=[history, history])
    config = _config(_stage("n1", "frame"), _stage("n2", "clip"))

    result = ComfyCube(transport=client).run([_item()], config, context=_context(tmp_path))

    outputs = result.outcomes[0].outputs["outputs"]
    assert outputs["frame"]["filename"] == "frame.png"
    assert outputs["clip"] == {
        "filename": "clip.mp4",
        "subfolder": "",
        "type": "output",
        "server": _SERVER_LINK,
    }


def test_server_connection_object_and_state_reference_are_accepted(tmp_path: Path) -> None:
    client = _Client(histories=[_history("1")])
    item = CubeItem(
        key="a",
        inputs={
            "state": {
                "server": {
                    "contract_id": "c1",
                    "ip": "1.2.3.4",
                    "port": 40000,
                }
            }
        },
    )
    result = ComfyCube(transport=client).run(
        [item], _config(_stage("1", "out")), context=_context(tmp_path)
    )
    assert result.outcomes[0].status is CubeOutcomeStatus.OK

    client2 = _Client(histories=[_history("1")])
    connection = ServerConnection("c1", "1.2.3.4", 40000, "L40S", "img")
    result2 = ComfyCube(transport=client2).run(
        [_item(server=connection)],
        _config(_stage("1", "out")),
        context=_context(tmp_path),
    )
    assert result2.outcomes[0].status is CubeOutcomeStatus.OK


def test_4xx_submit_fails_without_retry(tmp_path: Path) -> None:
    client = _Client(submit_errors=[ComfyError("ComfyUI: ошибка HTTP 400 на этапе submit")])

    result = ComfyCube(transport=client).run(
        [_item()], _config(_stage("1", "out")), context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert "400" in (result.outcomes[0].reason or "")
    assert client.submitted == []


def test_4xx_history_fails_without_retry(tmp_path: Path) -> None:
    client = _Client(history_errors=[ComfyError("ComfyUI: ошибка HTTP 401 на этапе история")])

    result = ComfyCube(transport=client).run(
        [_item()], _config(_stage("1", "out")), context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert len(client.submitted) == 1


@pytest.mark.parametrize("status", [408, 425, 429, 500, 502, 503])
@pytest.mark.parametrize("body", ["forbidden", "permission denied", "unauthorized"])
def test_retryable_http_status_beats_body_markers(tmp_path: Path, status: int, body: str) -> None:
    client = _Client(
        submit_errors=[ComfyError(f"ComfyUI: ошибка HTTP {status} на этапе submit: {body}")]
    )

    result = ComfyCube(transport=client, attempts=1).run(
        [_item()], _config(_stage("1", "out")), context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY


def test_explicit_response_status_beats_body_marker(tmp_path: Path) -> None:
    class _StatusError(Exception):
        status_code = 503

    client = _Client(submit_errors=[_StatusError("permission denied")])

    result = ComfyCube(transport=client, attempts=1).run(
        [_item()], _config(_stage("1", "out")), context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY


def test_5xx_submit_retries_bounded_attempts_then_returns_retry(tmp_path: Path) -> None:
    failures = [ComfyError("ComfyUI: ошибка HTTP 503") for _ in range(3)]
    client = _Client(submit_errors=failures)

    result = ComfyCube(transport=client, attempts=3).run(
        [_item()], _config(_stage("1", "out")), context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert client.submit_errors == []
    assert client.submitted == []


def test_transient_history_error_is_retried_on_same_server(tmp_path: Path) -> None:
    client = _Client(
        history_errors=[ComfyError("ComfyUI: ошибка HTTP 502")],
        histories=[_history("1")],
    )

    result = ComfyCube(transport=client, attempts=3).run(
        [_item()], _config(_stage("1", "out")), context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert len(client.submitted) == 2


def test_empty_or_invalid_history_is_retried_bounded(tmp_path: Path) -> None:
    client = _Client(histories=[{}, {"not_outputs": []}])

    result = ComfyCube(transport=client, attempts=2).run(
        [_item()], _config(_stage("1", "out")), context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert len(client.submitted) == 2


def test_missing_declared_output_or_invalid_artifact_is_retried(tmp_path: Path) -> None:
    client = _Client(
        histories=[
            {"outputs": {"other": {"images": [{"filename": "x.png"}]}}},
            {
                "outputs": {
                    "1": {
                        "images": [{"filename": "../evil.png", "subfolder": "", "type": "output"}]
                    }
                }
            },
        ]
    )

    result = ComfyCube(transport=client, attempts=2).run(
        [_item()], _config(_stage("1", "out")), context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert len(client.submitted) == 2


def test_timeout_stops_stage_with_retry_and_one_submit(tmp_path: Path) -> None:
    client = _Client(histories=[])
    now = 0.0

    def clock() -> float:
        return now

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    result = ComfyCube(
        transport=client,
        clock=clock,
        sleep=sleep,
        job_timeout=5,
        poll_interval=10,
        health_interval=60,
    ).run([_item()], _config(_stage("1", "out")), context=_context(tmp_path))

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert "5" in (result.outcomes[0].reason or "")
    assert len(client.submitted) == 1


def test_hanging_job_destroys_the_retained_server_and_retries(tmp_path: Path) -> None:
    destroyed: list[str] = []
    tracker = PassServerTracker()
    tracker.record_link(
        {**_SERVER, "retain": True},
        session=SimpleNamespace(destroy=lambda: destroyed.append("c1")),
        adopted=True,
        validated=True,
    )
    port = _RewindPort()
    context = CubeContext(
        data_dir=tmp_path / "data",
        work_dir=tmp_path / "work",
        servers=tracker,
        state=port,
    )
    now = 0.0

    def clock() -> float:
        return now

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    result = ComfyCube(
        transport=_HangingClient(),
        clock=clock,
        sleep=sleep,
        job_timeout=5,
        poll_interval=10,
        health_interval=60,
    ).run([_item()], _config(_stage("1", "out")), context=context)

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert destroyed == ["c1"]
    assert port.rewound and port.rewound[0][0] == "c1"
    assert port.rewound[0][1]
    assert tracker.lease.retained() == ()


def test_health_failures_stop_stage_with_retry(tmp_path: Path) -> None:
    client = _Client(
        histories=[],
        stats_errors=[ComfyError("down"), ComfyError("down"), ComfyError("down")],
    )
    now = 0.0

    def clock() -> float:
        return now

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    result = ComfyCube(
        transport=client,
        clock=clock,
        sleep=sleep,
        job_timeout=100,
        health_interval=5,
        health_fail_limit=3,
        poll_interval=5,
    ).run([_item()], _config(_stage("1", "out")), context=_context(tmp_path))

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert client.stats_calls == 3
    assert len(client.submitted) == 1


def test_failure_on_second_stage_does_not_return_partial_outputs(tmp_path: Path) -> None:
    client = _Client(histories=[_history("1")])
    client.history_errors = []
    config = _config(_stage("1", "first"), _stage("2", "second"))

    class _SecondFails(_Client):
        def submit(self, graph: dict[str, Any]) -> str:
            if "2" in graph:
                raise ComfyError("ComfyUI: ошибка HTTP 403")
            return super().submit(graph)

    failing = _SecondFails(histories=[_history("1")])
    result = ComfyCube(transport=failing, attempts=1).run(
        [_item()], config, context=_context(tmp_path)
    )
    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert dict(result.outcomes[0].outputs) == {}


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"stages": []},
        {"stages": "x"},
        {"stages": [None]},
        {"stages": [{}]},
        {"stages": [{"graph": _graph("1")}]},
        {"stages": [{"outputs": {"out": "1"}}]},
        {"stages": [{"graph": _graph("1"), "outputs": {}}]},
        {"stages": [{"graph": _graph("1"), "outputs": {"out": "missing"}}]},
        {"stages": [{"graph": {}, "outputs": {"out": "1"}}]},
        {"stages": [{"graph": [], "outputs": {"out": "1"}}]},
        {"stages": [{"graph": {"1": {"class_type": "X"}}, "outputs": {"out": "1"}}]},
        {"stages": [{"graph": {"1": {"inputs": {}}}, "outputs": {"out": "1"}}]},
        {"stages": [{"graph": {"1": {"class_type": "X", "inputs": []}}, "outputs": {"out": "1"}}]},
        {"stages": [{"graph": _graph("1"), "outputs": {"": "1"}}]},
        {"stages": [{"graph": _graph("1"), "outputs": {"out": "1"}, "extra": 1}]},
        {"stages": [_stage("1", "out"), _stage("2", "out")]},
    ],
)
def test_invalid_stage_config_is_permanent_and_makes_no_requests(
    tmp_path: Path,
    config: dict[str, Any],
) -> None:
    client = _Client(histories=[_history("1")])

    with pytest.raises(CubePermanentError):
        ComfyCube(transport=client).run([_item()], config, context=_context(tmp_path))

    assert client.submitted == []


def test_empty_items_return_empty_without_requests(tmp_path: Path) -> None:
    client = _Client(histories=[_history("1")])
    result = ComfyCube(transport=client).run(
        [], _config(_stage("1", "out")), context=_context(tmp_path)
    )
    assert result.outcomes == ()
    assert client.submitted == []


def test_mixed_contract_ids_raise_permanent_error(tmp_path: Path) -> None:
    other = {**_SERVER, "contract_id": "c2"}
    items = [_item("a"), _item("b", server=other)]
    with pytest.raises(CubePermanentError):
        ComfyCube(transport=_Client(histories=[_history("1")])).run(
            items, _config(_stage("1", "out")), context=_context(tmp_path)
        )


def test_missing_server_is_failed_without_request(tmp_path: Path) -> None:
    client = _Client(histories=[_history("1")])
    result = ComfyCube(transport=client).run(
        [CubeItem(key="a", inputs={})],
        _config(_stage("1", "out")),
        context=_context(tmp_path),
    )
    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert client.submitted == []


def test_graph_input_missing_output_node_fails_without_submit(tmp_path: Path) -> None:
    client = _Client(histories=[_history("1")])
    item = CubeItem(
        key="a",
        inputs={"server": _SERVER, "graph": _graph("1")},
    )
    config = _config({"graph_input": "graph", "outputs": {"out": "missing"}})
    result = ComfyCube(transport=client).run(
        [item],
        config,
        context=_context(tmp_path),
    )
    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert "missing" in (result.outcomes[0].reason or "")
    assert client.submitted == []


def test_graph_input_valid_graph_runs_and_returns_declared_output(tmp_path: Path) -> None:
    client = _Client(histories=[_history("1")])
    item = CubeItem(
        key="a",
        inputs={"server": _SERVER, "graph": _graph("1")},
    )
    config = _config({"graph_input": "graph", "outputs": {"out": "1"}})
    result = ComfyCube(transport=client).run(
        [item],
        config,
        context=_context(tmp_path),
    )
    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert len(client.submitted) == 1
