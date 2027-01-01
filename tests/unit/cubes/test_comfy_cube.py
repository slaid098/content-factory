"""Hermetic tests of the multi-stage ComfyUI cube."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.exceptions.generator import ComfyError, ShellPermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcomeStatus,
)
from content_factory.schemas.generator.server import ServerConnection
from content_factory.services.cubes.comfy import ComfyCube
from content_factory.services.cubes.comfy_stage import _Stage, stage_fingerprint
from content_factory.services.cubes.seeding import SEED_MAX, SEED_MIN, seed_in_range
from content_factory.services.cubes.server_shell import (
    COMFY_EMBEDDINGS_DIR,
    COMFY_INPUT_DIR,
)
from content_factory.services.cubes.server_tracker import PassServerTracker
from content_factory.services.generator.comfy_client import ComfyClient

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


def _noise_graph(seed: int | None = None) -> dict[str, Any]:
    inputs: dict[str, Any] = {} if seed is None else {"noise_seed": seed}
    return {"7": {"class_type": "RandomNoise", "inputs": inputs}}


def _seed_config(**seed: Any) -> dict[str, Any]:
    return _config(
        {
            "graph": _noise_graph(),
            "outputs": {"out": "7"},
            "seed": {"node": "7", **seed},
        }
    )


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

    def submit(
        self,
        graph: dict[str, Any],
        *,
        extra_data: Mapping[str, Any] | None = None,
    ) -> str:
        del extra_data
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


def test_completion_only_stage_runs_before_output_stage_and_returns_no_artifact(
    tmp_path: Path,
) -> None:
    client = _Client(
        histories=[
            {"outputs": {"3": {"conditioning": [{"filename": "h3venc_01.safetensors"}]}}},
            _history("10", {"filename": "h3v_00001_.mp4", "subfolder": "", "type": "output"}),
        ]
    )
    config = _config(
        {"graph": _graph("3"), "outputs": {}},
        _stage("10", "video"),
    )

    result = ComfyCube(transport=client).run([_item()], config, context=_context(tmp_path))

    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.OK
    assert [list(graph) for graph in client.submitted] == [["3"], ["10"]]
    assert outcome.outputs == {
        "outputs": {
            "video": {
                "filename": "h3v_00001_.mp4",
                "subfolder": "",
                "type": "output",
                "server": _SERVER_LINK,
            }
        }
    }


def test_completion_only_stage_retries_when_history_outputs_are_empty(tmp_path: Path) -> None:
    client = _Client(histories=[{"outputs": {}}])
    result = ComfyCube(transport=client, attempts=1).run(
        [_item()],
        _config({"graph": _graph("3"), "outputs": {}}),
        context=_context(tmp_path),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert "пустой outputs" in (result.outcomes[0].reason or "")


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
        def submit(
            self,
            graph: dict[str, Any],
            *,
            extra_data: Mapping[str, Any] | None = None,
        ) -> str:
            if "2" in graph:
                raise ComfyError("ComfyUI: ошибка HTTP 403")
            return super().submit(graph, extra_data=extra_data)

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
        {"stages": [{"graph": _graph("1"), "outputs": []}]},
        {"stages": [{"graph": _graph("1"), "outputs": {"out": "missing"}}]},
        {"stages": [{"graph": {}, "outputs": {"out": "1"}}]},
        {"stages": [{"graph": [], "outputs": {"out": "1"}}]},
        {"stages": [{"graph": {"1": {"class_type": "X"}}, "outputs": {"out": "1"}}]},
        {"stages": [{"graph": {"1": {"inputs": {}}}, "outputs": {"out": "1"}}]},
        {"stages": [{"graph": {"1": {"class_type": "X", "inputs": []}}, "outputs": {"out": "1"}}]},
        {"stages": [{"graph": _graph("1"), "outputs": {"": "1"}}]},
        {"stages": [{"graph": _graph("1"), "outputs": {"out": "1"}, "extra": 1}]},
        {"stages": [{"graph": _noise_graph(), "outputs": {"out": "7"}, "seed": {}}]},
        {"stages": [{"graph": _noise_graph(), "outputs": {"out": "7"}, "seed": {"node": "9"}}]},
        {
            "stages": [
                {
                    "graph": _noise_graph(),
                    "outputs": {"out": "7"},
                    "seed": {"node": "7", "extra": 1},
                }
            ]
        },
        {
            "stages": [
                {
                    "graph": _noise_graph(),
                    "outputs": {"out": "7"},
                    "seed": {"node": "7", "input": ""},
                }
            ]
        },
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


def test_stage_seed_from_item_key_lands_in_noise_seed(tmp_path: Path) -> None:
    client = _Client(histories=[_history("7"), _history("7")])
    result = ComfyCube(transport=client).run(
        [_item("refill-000001"), _item("refill-000002")],
        _seed_config(),
        context=_context(tmp_path),
    )
    assert [outcome.status for outcome in result.outcomes] == [CubeOutcomeStatus.OK] * 2
    first, second = (graph["7"]["inputs"]["noise_seed"] for graph in client.submitted)
    assert first == seed_in_range("refill-000001", 1)
    assert second == seed_in_range("refill-000002", 1)
    assert first != second
    assert SEED_MIN <= first <= SEED_MAX
    assert SEED_MIN <= second <= SEED_MAX


def test_stage_seed_is_reproducible_for_the_same_item_key(tmp_path: Path) -> None:
    def _seed_of(item_key: str) -> int:
        client = _Client(histories=[_history("7")])
        result = ComfyCube(transport=client).run(
            [_item(item_key)],
            _seed_config(),
            context=_context(tmp_path),
        )
        assert result.outcomes[0].status is CubeOutcomeStatus.OK
        return int(client.submitted[0]["7"]["inputs"]["noise_seed"])

    assert _seed_of("refill-000003") == _seed_of("refill-000003")
    assert _seed_of("refill-000003") == seed_in_range("refill-000003", 1)


def test_stage_seed_distinguishes_variants_with_the_same_item_key(tmp_path: Path) -> None:
    def _seed_of(variant_id: str) -> int:
        client = _Client(histories=[_history("7")])
        result = ComfyCube(transport=client).run(
            [_item("refill-000001")],
            _seed_config(),
            context=CubeContext(
                data_dir=tmp_path / "data",
                work_dir=tmp_path / "work",
                variant_id=variant_id,
            ),
        )
        assert result.outcomes[0].status is CubeOutcomeStatus.OK
        return int(client.submitted[0]["7"]["inputs"]["noise_seed"])

    shorthand = _seed_of("shy")
    assert shorthand == seed_in_range("refill-000001", 1, variant_id="shy")
    assert shorthand != _seed_of("attractive")


def test_stage_seed_replaces_static_noise_seed(tmp_path: Path) -> None:
    client = _Client(histories=[_history("7")])
    config = _config(
        {
            "graph": _noise_graph(60001),
            "outputs": {"out": "7"},
            "seed": {"node": "7"},
        }
    )
    result = ComfyCube(transport=client).run(
        [_item("refill-000004")],
        config,
        context=_context(tmp_path),
    )
    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    submitted = client.submitted[0]["7"]["inputs"]["noise_seed"]
    assert submitted == seed_in_range("refill-000004", 1)
    assert submitted != 60001


def test_stage_seed_applies_to_graph_input_document(tmp_path: Path) -> None:
    client = _Client(histories=[_history("7")])
    document = _noise_graph()
    item = CubeItem(key="refill-000005", inputs={"server": _SERVER, "graph": document})
    config = _config(
        {
            "graph_input": "graph",
            "outputs": {"out": "7"},
            "seed": {"node": "7", "input": "noise_seed"},
        }
    )
    result = ComfyCube(transport=client).run(
        [item],
        config,
        context=_context(tmp_path),
    )
    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert client.submitted[0]["7"]["inputs"]["noise_seed"] == seed_in_range("refill-000005", 1)
    assert document["7"]["inputs"] == {}


def test_stage_seed_missing_node_fails_without_submit(tmp_path: Path) -> None:
    client = _Client(histories=[_history("7")])
    item = CubeItem(key="refill-000006", inputs={"server": _SERVER, "graph": _noise_graph()})
    config = _config(
        {
            "graph_input": "graph",
            "outputs": {"out": "7"},
            "seed": {"node": "9"},
        }
    )
    result = ComfyCube(transport=client).run(
        [item],
        config,
        context=_context(tmp_path),
    )
    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert "9" in (result.outcomes[0].reason or "")
    assert client.submitted == []


class _LocalComfyTree:
    """Local stand-in of the remote ComfyUI tree used by the SSH fake."""

    def __init__(self, root: Path, events: list[str], error: Exception | None = None) -> None:
        self.root = root
        self.events = events
        self.error = error

    def path(self, remote: str) -> Path:
        return self.root / remote.removeprefix("/workspace/")

    def newest(
        self,
        connection: ServerConnection,
        directory: str,
        prefix: str,
        suffix: str,
    ) -> str | None:
        del connection
        if self.error is not None:
            raise self.error
        matches = sorted(
            self.path(directory).glob(f"{prefix}_*{suffix}"),
            key=lambda path: path.stat().st_mtime_ns,
        )
        if not matches:
            return None
        return f"{directory}/{matches[-1].name}"

    def exists(self, connection: ServerConnection, path: str) -> bool:
        del connection
        return self.path(path).is_file()

    def move(self, connection: ServerConnection, source: str, destination: str) -> None:
        del connection
        target = self.path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.path(source).replace(target)
        self.events.append(f"move:{destination}")

    def run(self, connection: ServerConnection, command: str) -> str:
        del connection
        self.events.append(f"run:{command}")
        return ""


class _TransitionClient(_Client):
    """ComfyUI fake exposing free and object_info over a local loader tree."""

    def __init__(
        self,
        root: Path,
        events: list[str],
        histories: list[Any] | None = None,
    ) -> None:
        super().__init__(histories=histories)
        self.root = root
        self.events = events
        self.frees = 0
        self.info: list[str] = []

    def submit(
        self,
        graph: dict[str, Any],
        *,
        extra_data: Mapping[str, Any] | None = None,
    ) -> str:
        prompt_id = super().submit(graph, extra_data=extra_data)
        self.events.append(f"submit:{list(graph)[0]}")
        return prompt_id

    def free(self) -> None:
        self.frees += 1
        self.events.append("free")

    def object_info(self, node_class: str) -> dict[str, Any]:
        self.info.append(node_class)
        self.events.append(f"info:{node_class}")
        folder = (
            self.root / "ComfyUI" / "models" / "embeddings"
            if node_class == "ConditioningLoader"
            else self.root / "ComfyUI" / "input"
        )
        names = [path.name for path in sorted(folder.iterdir())]
        input_name = "conditioning_name" if node_class == "ConditioningLoader" else "latent"
        return {"input": {"required": {input_name: [names]}}}


class _SlowReloadClient(_TransitionClient):
    """Transition client whose server answers only after a restart delay."""

    def __init__(
        self,
        root: Path,
        events: list[str],
        clock: Any,
        ready_at: float,
        histories: list[Any] | None = None,
    ) -> None:
        super().__init__(root, events, histories=histories)
        self._clock = clock
        self._ready_at = ready_at
        self.stats_calls = 0

    def system_stats(self) -> dict[str, Any]:
        self.stats_calls += 1
        if self._clock() < self._ready_at:
            raise ComfyError("ComfyUI не отвечает после reload")
        return {"system": {}}


def _comfy_tree(tmp_path: Path) -> Path:
    root = tmp_path / "remote"
    for folder in (
        root / "ComfyUI" / "output",
        root / "ComfyUI" / "models" / "embeddings",
        root / "ComfyUI" / "input",
    ):
        folder.mkdir(parents=True, exist_ok=True)
    return root


def _transition_config() -> dict[str, Any]:
    return {
        "conditioning": {
            "prefix": "h3venc_01",
            "destination": "h3venc_01.safetensors",
        },
        "latent": {
            "prefix": "h3vlatent_544x960",
            "destination": "h3vlatent_544x960.latent",
        },
    }


def _retained_tracker(destroyed: list[str]) -> PassServerTracker:
    tracker = PassServerTracker()
    tracker.record_link(
        {**_SERVER, "retain": True},
        session=SimpleNamespace(destroy=lambda: destroyed.append("c1")),
        adopted=True,
        validated=True,
    )
    return tracker


def _stage_fingerprint(stage: dict[str, Any]) -> str:
    parsed = _Stage(graph=stage["graph"], outputs=tuple(stage["outputs"].items()))
    return stage_fingerprint(parsed, "c1")


def _state_with_second_record(
    stage2: dict[str, Any],
    **record: Any,
) -> dict[str, Any]:
    stage1 = _stage("1", "conditioning")
    return {
        "comfy": {
            "contract_id": "c1",
            "stages": {
                "1": {
                    "fingerprint": _stage_fingerprint(stage1),
                    "status": "completed",
                    "stage": 1,
                    "persisted": True,
                    "prompt_id": "p1",
                    "outputs": {
                        "conditioning": {
                            "filename": "cond.bin",
                            "subfolder": "",
                            "type": "output",
                        }
                    },
                },
                "2": {
                    "fingerprint": _stage_fingerprint(stage2),
                    "stage": 2,
                    "persisted": True,
                    **record,
                },
            },
        }
    }


def test_transition_moves_encode_artifacts_before_sample_and_keeps_lease(
    tmp_path: Path,
) -> None:
    root = _comfy_tree(tmp_path)
    output = root / "ComfyUI" / "output"
    (output / "h3venc_01_00001_.safetensors").write_bytes(b"encode")
    (output / "h3vlatent_544x960_00001_.latent").write_bytes(b"latent")
    events: list[str] = []
    client = _TransitionClient(
        root,
        events,
        histories=[
            _history("1", {"filename": "cond.bin", "subfolder": "", "type": "output"}),
            _history("2", {"filename": "clip.mp4", "subfolder": "", "type": "output"}),
        ],
    )
    config = _config(
        {**_stage("1", "conditioning")},
        {**_stage("2", "video"), "transition": _transition_config()},
    )
    destroyed: list[str] = []
    tracker = _retained_tracker(destroyed)
    context = CubeContext(
        data_dir=tmp_path / "data",
        work_dir=tmp_path / "work",
        servers=tracker,
    )

    result = ComfyCube(transport=client, shell=_LocalComfyTree(root, events)).run(
        [_item()], config, context=context
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert [list(graph) for graph in client.submitted] == [["1"], ["2"]]
    assert (root / "ComfyUI" / "models" / "embeddings" / "h3venc_01.safetensors").read_bytes() == (
        b"encode"
    )
    assert (root / "ComfyUI" / "input" / "h3vlatent_544x960.latent").read_bytes() == b"latent"
    assert client.frees == 1
    assert client.info == ["ConditioningLoader", "LoadLatent"]
    assert events == [
        "submit:1",
        f"move:{COMFY_EMBEDDINGS_DIR}/h3venc_01.safetensors",
        f"move:{COMFY_INPUT_DIR}/h3vlatent_544x960.latent",
        "free",
        "info:ConditioningLoader",
        "info:LoadLatent",
        "submit:2",
    ]
    assert tracker.lease.retained() == ("c1",)
    assert destroyed == []


def test_transition_reload_waits_for_comfyui_before_sample_submit(tmp_path: Path) -> None:
    root = _comfy_tree(tmp_path)
    output = root / "ComfyUI" / "output"
    (output / "h3venc_01_00001_.safetensors").write_bytes(b"encode")
    (output / "h3vlatent_544x960_00001_.latent").write_bytes(b"latent")
    now = [0.0]

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    events: list[str] = []
    client = _SlowReloadClient(
        root,
        events,
        clock,
        ready_at=5.0,
        histories=[
            _history("1", {"filename": "cond.bin", "subfolder": "", "type": "output"}),
            _history("2", {"filename": "clip.mp4", "subfolder": "", "type": "output"}),
        ],
    )
    transition = {**_transition_config(), "reload": "restart-comfy"}
    config = _config(
        {**_stage("1", "conditioning")},
        {**_stage("2", "video"), "transition": transition},
    )

    result = ComfyCube(
        transport=client,
        shell=_LocalComfyTree(root, events),
        clock=clock,
        sleep=sleep,
    ).run([_item()], config, context=_context(tmp_path))

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert client.stats_calls == 4
    assert events == [
        "submit:1",
        f"move:{COMFY_EMBEDDINGS_DIR}/h3venc_01.safetensors",
        f"move:{COMFY_INPUT_DIR}/h3vlatent_544x960.latent",
        "free",
        "run:restart-comfy",
        "info:ConditioningLoader",
        "info:LoadLatent",
        "submit:2",
    ]


def test_transition_retry_keeps_the_retained_lease(tmp_path: Path) -> None:
    root = _comfy_tree(tmp_path)
    events: list[str] = []
    client = _TransitionClient(root, events, histories=[_history("1", {"filename": "cond.bin"})])
    config = _config(
        {**_stage("1", "conditioning")},
        {**_stage("2", "video"), "transition": _transition_config()},
    )
    destroyed: list[str] = []
    tracker = _retained_tracker(destroyed)
    context = CubeContext(
        data_dir=tmp_path / "data",
        work_dir=tmp_path / "work",
        servers=tracker,
    )

    result = ComfyCube(transport=client, shell=_LocalComfyTree(root, events)).run(
        [_item()], config, context=context
    )

    outcome = result.outcomes[0]
    assert outcome.status is CubeOutcomeStatus.RETRY
    assert outcome.reason and "output" in outcome.reason
    assert len(client.submitted) == 1
    assert client.frees == 0
    assert tracker.lease.retained() == ("c1",)
    assert destroyed == []


def test_transition_shell_4xx_is_permanent(tmp_path: Path) -> None:
    root = _comfy_tree(tmp_path)
    events: list[str] = []
    client = _TransitionClient(root, events, histories=[_history("1", {"filename": "cond.bin"})])
    config = _config(
        {**_stage("1", "conditioning")},
        {**_stage("2", "video"), "transition": _transition_config()},
    )
    shell = _LocalComfyTree(
        root,
        events,
        error=ShellPermanentError("ssh отказал (код 255): Permission denied"),
    )

    result = ComfyCube(transport=client, shell=shell).run(
        [_item()], config, context=_context(tmp_path)
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.FAILED
    assert "encode→sample" in (result.outcomes[0].reason or "")
    assert len(client.submitted) == 1
    assert client.frees == 0


def test_durable_saved_prompt_skips_transition_and_submit(tmp_path: Path) -> None:
    root = _comfy_tree(tmp_path)
    stage1 = _stage("1", "conditioning")
    stage2 = {**_stage("2", "video"), "transition": _transition_config()}
    state = _state_with_second_record(stage2, status="submitted", prompt_id="p2")
    events: list[str] = []
    client = _TransitionClient(
        root,
        events,
        histories=[_history("2", {"filename": "clip.mp4", "subfolder": "", "type": "output"})],
    )

    result = ComfyCube(transport=client, shell=_LocalComfyTree(root, events)).run(
        [CubeItem(key="a", inputs={"server": _SERVER}, state=state)],
        _config(stage1, stage2),
        context=CubeContext(
            data_dir=tmp_path / "data",
            work_dir=tmp_path / "work",
            state=_RewindPort(),
        ),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert client.submitted == []
    assert client.frees == 0
    assert events == []


def test_durable_transition_marker_prevents_repeat_after_retry(tmp_path: Path) -> None:
    root = _comfy_tree(tmp_path)
    stage1 = _stage("1", "conditioning")
    stage2 = {**_stage("2", "video"), "transition": _transition_config()}
    state = _state_with_second_record(stage2, status="intent", transition_done=True)
    events: list[str] = []
    client = _TransitionClient(
        root,
        events,
        histories=[_history("2", {"filename": "clip.mp4", "subfolder": "", "type": "output"})],
    )

    result = ComfyCube(transport=client, shell=_LocalComfyTree(root, events)).run(
        [CubeItem(key="a", inputs={"server": _SERVER}, state=state)],
        _config(stage1, stage2),
        context=CubeContext(
            data_dir=tmp_path / "data",
            work_dir=tmp_path / "work",
            state=_RewindPort(),
        ),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.OK
    assert [list(graph) for graph in client.submitted] == [["2"]]
    assert client.frees == 0
    assert events == ["submit:2"]


def test_lost_lease_before_stage_returns_retry_without_submit(tmp_path: Path) -> None:
    destroyed: list[str] = []
    tracker = _retained_tracker(destroyed)
    tracker.lease.allow_renewal = lambda *args, **kwargs: False
    client = _Client(histories=[_history("1")])

    result = ComfyCube(transport=client).run(
        [_item()],
        _config(_stage("1", "out")),
        context=CubeContext(
            data_dir=tmp_path / "data",
            work_dir=tmp_path / "work",
            servers=tracker,
        ),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert "аренда" in (result.outcomes[0].reason or "")
    assert client.submitted == []
    assert destroyed == ["c1"]
    assert tracker.lease.retained() == ()


def test_lost_lease_during_wait_stops_stage_and_retires_server(tmp_path: Path) -> None:
    destroyed: list[str] = []
    tracker = _retained_tracker(destroyed)
    original = tracker.lease.allow_renewal
    calls = {"n": 0}

    def flaky(
        contract_id: str,
        *,
        now: float | None = None,
        ttl: float | None = None,
    ) -> bool:
        calls["n"] += 1
        if calls["n"] > 2:
            return False
        return original(contract_id, now=now, ttl=ttl)

    tracker.lease.allow_renewal = flaky
    now = [0.0]

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    client = _Client(histories=[])
    result = ComfyCube(
        transport=client,
        clock=clock,
        sleep=sleep,
        attempts=1,
        poll_interval=700.0,
        job_timeout=10000.0,
        health_interval=10000.0,
    ).run(
        [_item()],
        _config(_stage("1", "out")),
        context=CubeContext(
            data_dir=tmp_path / "data",
            work_dir=tmp_path / "work",
            servers=tracker,
        ),
    )

    assert result.outcomes[0].status is CubeOutcomeStatus.RETRY
    assert "аренда" in (result.outcomes[0].reason or "")
    assert len(client.submitted) == 1
    assert destroyed == ["c1"]
    assert tracker.lease.retained() == ()


def test_comfy_client_submit_posts_item_extra_data() -> None:
    connection = ServerConnection("c1", "1.2.3.4", 40000, "L40S", "img")
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"prompt_id": "p1"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = ComfyClient(connection, client=http)
        assert (
            client.submit(
                {"1": {"class_type": "X"}},
                extra_data={"content_factory_item": "item-1"},
            )
            == "p1"
        )

    assert captured == {
        "prompt": {"1": {"class_type": "X"}},
        "extra_data": {"content_factory_item": "item-1"},
    }


def test_comfy_client_free_and_object_info_over_http() -> None:
    connection = ServerConnection("c1", "1.2.3.4", 40000, "L40S", "img")
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/free":
            assert json.loads(request.content) == {
                "unload_models": True,
                "free_memory": True,
            }
            return httpx.Response(200, json={})
        if request.url.path in ("/object_info", "/object_info/LoadLatent"):
            return httpx.Response(
                200,
                json={
                    "ConditioningLoader": {"input": {}},
                    "LoadLatent": {
                        "input": {
                            "required": {
                                "latent": [
                                    "COMBO",
                                    {"options": ["h3vlatent_544x960.latent"]},
                                ]
                            }
                        }
                    },
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = ComfyClient(connection, client=http)
        client.free()
        info = client.object_info("LoadLatent")
        catalog = client.object_info()

    assert seen == [
        ("POST", "/free"),
        ("GET", "/object_info/LoadLatent"),
        ("GET", "/object_info"),
    ]
    assert info["input"]["required"]["latent"][1]["options"] == ["h3vlatent_544x960.latent"]
    assert set(catalog) == {"ConditioningLoader", "LoadLatent"}

    def broken(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(400, text="forbidden")

    with httpx.Client(transport=httpx.MockTransport(broken)) as http:
        client = ComfyClient(connection, client=http)
        with pytest.raises(ComfyError, match="400"):
            client.free()
        with pytest.raises(ComfyError, match="400"):
            client.object_info("LoadLatent")
