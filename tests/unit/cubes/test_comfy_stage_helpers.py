"""Unit tests of Comfy stage primitives, discovery helpers and config parsing."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import CubeItem
from content_factory.services.cubes import comfy_config, comfy_stage
from content_factory.services.cubes._shared import _ServerRef
from content_factory.services.cubes.comfy_stage import (
    _Options,
    _Stage,
    _StageHealth,
    _StagePermanent,
    _StageTimeout,
    _StageTransient,
)

_GRAPH = {"1": {"class_type": "Node", "inputs": {"x": 1}}}
_STAGE = _Stage(graph=_GRAPH, outputs=(("video", "1"),))
_OUTPUT = {"gifs": [{"filename": "a.mp4", "subfolder": "", "type": "output"}]}


def test_stage_record_recomputes_changed_fingerprint_and_state_prompts() -> None:
    state: dict[str, Any] = {"comfy": {"stages": {"1": {"fingerprint": "old"}}}}
    ref = _ServerRef(contract_id="c1")
    bucket, stages, record = comfy_stage.stage_record(state, ref, _STAGE, 1)
    assert bucket["contract_id"] == "c1"
    assert record is stages["1"]
    assert record["status"] == "intent"
    assert comfy_stage.stage_record(state, ref, _STAGE, 1)[2] is record
    assert comfy_stage.state_prompts(
        CubeItem(key="i", state={"comfy": {"stages": {"1": {"prompt_id": " p1 "}}}})
    ) == {"p1"}
    assert comfy_stage.state_prompts(CubeItem(key="i", state={"comfy": "bad"})) == set()
    assert comfy_stage.state_prompts(CubeItem(key="i", state={"comfy": {"stages": []}})) == set()
    assert comfy_stage.state_prompts(SimpleNamespace(state=[])) == set()  # type: ignore[arg-type]


def test_wait_history_health_timeout_and_errors() -> None:
    times = iter([0.0, 0.0, 1.0, 6.0])

    class _Client:
        def __init__(self, stats: Any) -> None:
            self.stats = stats

        def system_stats(self) -> None:
            if isinstance(self.stats, BaseException):
                raise self.stats

        def history(self, prompt_id: str) -> object | None:
            del prompt_id
            return None

    opts = _Options(
        attempts=1, job_timeout=5.0, health_interval=1.0, health_fail_limit=1, poll_interval=0
    )
    with pytest.raises(_StageHealth):
        comfy_stage.wait_history(
            lambda: next(times), lambda _s: None, _Client(RuntimeError("down")), "p1", opts
        )
    clock = [0.0]

    def tick(seconds: float) -> None:
        clock[0] += seconds + 10.0

    with pytest.raises(_StageTimeout):
        comfy_stage.wait_history(
            lambda: clock[0], tick, _Client(None), "p1", _Options(1, 1.0, 10.0, 1, 0)
        )
    assert comfy_stage.health_failed(object()) is False


def test_wait_history_classifies_history_errors_and_empty_results() -> None:
    opts = _Options(1, 10.0, 10.0, 1, 0)

    class _Client:
        def __init__(self, exc: Exception | None = None, value: Any = None) -> None:
            self.exc = exc
            self.value = value

        def history(self, prompt_id: str) -> object | None:
            del prompt_id
            if self.exc is not None:
                raise self.exc
            return self.value

    with pytest.raises(_StagePermanent):
        comfy_stage.wait_history(
            lambda: 0.0, lambda _s: None, _Client(RuntimeError("HTTP 400 bad")), "p1", opts
        )
    with pytest.raises(_StageTransient):
        comfy_stage.wait_history(
            lambda: 0.0, lambda _s: None, _Client(RuntimeError("timeout")), "p1", opts
        )
    with pytest.raises(_StageTransient):
        comfy_stage.wait_history(lambda: 0.0, lambda _s: None, _Client(value={}), "p1", opts)


def test_history_readers_support_history_all_and_missing_clients() -> None:
    class _All:
        def history_all(self) -> dict[str, Any]:
            return {"p1": {"outputs": {}}}

    assert comfy_stage.read_history(_All(), "p1") == {"outputs": {}}
    assert comfy_stage.read_history(object(), "p1") is None


def test_entry_parsers_cover_mappings_and_sequences() -> None:
    prompt = _GRAPH
    assert comfy_stage.entry_prompt_id({"prompt_id": " p1 "}) == "p1"
    assert comfy_stage.entry_prompt_id({"prompt": ["id", " p2 "]}) == "p2"
    assert comfy_stage.entry_prompt_id({"prompt": ["id", 3]}) is None
    assert comfy_stage.entry_prompt_id([1, "p3"]) == "p3"
    assert comfy_stage.entry_prompt_id([1, 2, "p4"]) == "p4"
    assert comfy_stage.entry_prompt_id([1]) is None
    assert comfy_stage.entry_prompt_id({"prompt": ["id"]}) is None
    assert comfy_stage.entry_prompt_id({"x": 1}) is None
    assert comfy_stage.entry_graph({"prompt": prompt}) is prompt
    assert comfy_stage.entry_graph({"prompt": [1, "p", prompt]}) is prompt
    assert comfy_stage.entry_graph([1, "p", prompt]) is prompt
    assert comfy_stage.entry_graph({"prompt": [1, "p"]}) is None
    assert comfy_stage.graph_like({"x": 1}) == {"x": 1}
    assert comfy_stage.graph_like({1: "bad"}) is None
    assert comfy_stage.graph_like({}) is None


def test_extract_outputs_wrapped_and_failure_modes() -> None:
    stage = _Stage(graph=_GRAPH, outputs=(("video", "1"), ("image", "2")))
    wrapped = {"p1": {"outputs": {"1": _OUTPUT, "2": {"images": _OUTPUT["gifs"]}}}}
    result = comfy_stage.extract_outputs(wrapped, stage)
    assert set(result) == {"video", "image"}
    with pytest.raises(_StageTransient):
        comfy_stage.extract_outputs(
            {"outputs": {"1": _OUTPUT}}, _Stage(_GRAPH, (("missing", "9"),))
        )
    with pytest.raises(_StageTransient):
        comfy_stage.extract_outputs({"outputs": {"1": {"videos": ["bad"]}}}, _STAGE)
    with pytest.raises(_StageTransient):
        comfy_stage.extract_outputs({"outputs": {}}, _STAGE)
    with pytest.raises(_StageTransient):
        comfy_stage.extract_outputs({"a": {}, "b": {}}, _STAGE)
    with pytest.raises(_StageTransient):
        comfy_stage.extract_outputs({"p1": "bad"}, _STAGE)
    with pytest.raises(_StageTransient):
        comfy_stage.extract_outputs({"outputs": {"1": {"images": []}}}, _STAGE)
    with pytest.raises(_StageTransient):
        comfy_stage.extract_outputs(
            {"outputs": {"1": {"images": [{"filename": "../x", "type": "output"}]}}},
            _STAGE,
        )


def test_extract_outputs_of_completion_only_stage_returns_empty_after_history_check() -> None:
    stage = _Stage(graph=_GRAPH, outputs=())
    assert comfy_stage.extract_outputs({"outputs": {"1": _OUTPUT}}, stage) == {}
    with pytest.raises(_StageTransient):
        comfy_stage.extract_outputs({"outputs": {}}, stage)
    with pytest.raises(_StageTransient):
        comfy_stage.extract_outputs({"p1": "bad"}, stage)


def test_discover_prompt_queue_and_history_candidates() -> None:
    fp = comfy_stage.stage_fingerprint(_STAGE, "c1")

    class _Client:
        def __init__(self, queue: Any = None, history: Any = None) -> None:
            self._queue = queue
            self._history = history

        def queue(self) -> Any:
            if isinstance(self._queue, BaseException):
                raise self._queue
            return self._queue

        def history_all(self) -> Any:
            if isinstance(self._history, BaseException):
                raise self._history
            return self._history

    strong = {"queue_running": [[0, "p1", _GRAPH]]}
    weak = {"queue_pending": [[1, "p2"]]}
    assert comfy_stage.discover_prompt(_Client(queue=strong), _STAGE, fp, "c1", set())[:2] == (
        "found",
        "p1",
    )
    assert comfy_stage.discover_prompt(_Client(queue=weak), _STAGE, fp, "c1", set())[0] == "none"
    assert (
        comfy_stage.discover_prompt(
            _Client(queue={"queue_pending": [[1, "p2"], [2, "p3"]]}), _STAGE, fp, "c1", set()
        )[0]
        == "none"
    )
    assert (
        comfy_stage.discover_prompt(
            _Client(queue=RuntimeError("HTTP 400")), _STAGE, fp, "c1", set()
        )[0]
        == "permanent"
    )
    transient = _Client(queue=RuntimeError("boom"), history=RuntimeError("later"))
    assert comfy_stage.discover_prompt(transient, _STAGE, fp, "c1", set())[0] == "transient"
    assert comfy_stage.discover_prompt(object(), _STAGE, fp, "c1", set())[0] == "none"
    history_fail = _Client(
        queue={"queue_running": [], "queue_pending": []}, history=RuntimeError("HTTP 400")
    )
    assert comfy_stage.discover_prompt(history_fail, _STAGE, fp, "c1", set())[0] == "permanent"
    assert comfy_stage.queue_candidate("bad", _STAGE, "c1", set()) is None
    taken = {"queue_running": [[0, "p1", _GRAPH]]}
    assert comfy_stage.queue_candidate(taken, _STAGE, "c1", {"p1"}) is None


def test_history_candidate_matches_graph_and_weak_entries() -> None:
    fp = comfy_stage.stage_fingerprint(_STAGE, "c1")
    entry = {"prompt": [1, "p1", _GRAPH], "outputs": {}}
    assert comfy_stage.history_candidate({"p1": entry}, _STAGE, "c1", fp, set()) == ("p1", True)
    assert comfy_stage.history_candidate({"p1": entry}, _STAGE, "c1", fp, {"p1"}) is None
    weak = {"p2": {"outputs": {}}}
    assert comfy_stage.history_candidate(weak, _STAGE, "c1", fp, set()) is None
    assert comfy_stage.history_candidate({"bad": "x"}, _STAGE, "c1", fp, set()) is None
    assert comfy_stage.history_candidate("bad", _STAGE, "c1", fp, set()) is None


def test_prompt_trace_variants_and_errors() -> None:
    class _Client:
        def __init__(
            self, *, queue: Any = "__absent__", history_all: Any = "__absent__", history: Any = None
        ) -> None:
            if queue != "__absent__":
                self.queue = _call(queue)
            if history_all != "__absent__":
                self.history_all = _call(history_all)
            if history is not None:
                self.history = history

    def _call(value: Any) -> Any:
        def invoke() -> Any:
            if isinstance(value, BaseException):
                raise value
            return value

        return invoke

    assert (
        comfy_stage.prompt_trace(_Client(queue={"queue_running": [[0, "p1"]]}), "p1") == "present"
    )
    assert (
        comfy_stage.prompt_trace(_Client(queue={"queue_pending": []}, history_all={"p1": {}}), "p1")
        == "present"
    )
    assert comfy_stage.prompt_trace(_Client(history_all={}), "p1") == "absent"
    assert comfy_stage.prompt_trace(object(), "p1") == "unknown"
    assert comfy_stage.prompt_trace(_Client(queue="bad"), "p1") == "absent"
    assert (
        comfy_stage.prompt_trace(_Client(queue={"queue_running": [[0, "other"]]}), "p1") == "absent"
    )
    assert comfy_stage.prompt_trace(_Client(history=lambda _p: None), "p1") == "absent"
    assert comfy_stage.prompt_trace(_Client(queue=RuntimeError("HTTP 400")), "p1") == "permanent"
    assert comfy_stage.prompt_trace(_Client(queue=RuntimeError("net")), "p1") == "transient"
    assert (
        comfy_stage.prompt_trace(_Client(history_all=RuntimeError("HTTP 404")), "p1") == "permanent"
    )
    assert comfy_stage.prompt_trace(_Client(history_all=RuntimeError("net")), "p1") == "transient"
    assert comfy_stage.prompt_trace(_Client(history=lambda _p: {"outputs": {}}), "p1") == "present"
    assert (
        comfy_stage.prompt_trace(
            _Client(history=lambda _p: (_ for _ in ()).throw(RuntimeError("HTTP 400"))), "p1"
        )
        == "permanent"
    )
    assert (
        comfy_stage.prompt_trace(
            _Client(history=lambda _p: (_ for _ in ()).throw(RuntimeError("net"))), "p1"
        )
        == "transient"
    )


def test_comfy_config_rejects_bad_graph_stage_and_options() -> None:
    with pytest.raises(CubePermanentError):
        comfy_config._parse_graph({}, 1)
    with pytest.raises(CubePermanentError):
        comfy_config._parse_graph({True: {"class_type": "X", "inputs": {}}}, 1)
    with pytest.raises(CubePermanentError):
        comfy_config._parse_graph(
            {"1": {"class_type": "X", "inputs": {}}, 1: {"class_type": "Y", "inputs": {}}}, 1
        )
    with pytest.raises(CubePermanentError):
        comfy_config._parse_graph({"1": "bad"}, 1)
    with pytest.raises(CubePermanentError):
        comfy_config._parse_stage({"graph": _GRAPH, "outputs": {}, "extra": 1}, 1)
    for bad_stage in (
        "bad",
        {"outputs": {"a": "1"}},
        {"graph": _GRAPH},
        {"graph": _GRAPH, "outputs": []},
        {"graph": _GRAPH, "outputs": {" ": "1"}},
        {"graph": _GRAPH, "outputs": {"a": "9"}},
    ):
        with pytest.raises(CubePermanentError):
            comfy_config._parse_stage(bad_stage, 1)
    completion_only = comfy_config._parse_stage({"graph": _GRAPH, "outputs": {}}, 1)
    assert completion_only.outputs == ()
    for bad_node in (
        {1.5: {"class_type": "X", "inputs": {}}},
        {"1": {"inputs": {}}},
        {"1": {"class_type": "X"}},
    ):
        with pytest.raises(CubePermanentError):
            comfy_config._parse_graph(bad_node, 1)
    with pytest.raises(CubePermanentError):
        comfy_config._parse_stages({"stages": []})
    with pytest.raises(CubePermanentError):
        comfy_config._parse_stages(
            {
                "stages": [
                    {"graph": _GRAPH, "outputs": {"a": "1"}},
                    {"graph": _GRAPH, "outputs": {"a": "1"}},
                ]
            }
        )
    with pytest.raises(CubePermanentError):
        comfy_config._config_int({"attempts": True}, "attempts", 1)
    with pytest.raises(CubePermanentError):
        comfy_config._config_float({"timeout": -1}, "timeout", 1.0)
    opts = comfy_config._parse_options(
        {
            "fail_limit": 2,
            "timeout": 3,
            "health_interval": 0.5,
            "poll_interval": 0.1,
            "attempts": 1,
        },
        _Options(1, 1.0, 1.0, 1, 0.5),
    )
    assert opts.health_fail_limit == 2
    assert opts.job_timeout == 3.0
