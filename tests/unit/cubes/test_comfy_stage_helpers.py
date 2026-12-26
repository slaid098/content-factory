"""Unit tests of Comfy stage primitives, discovery helpers and config parsing."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.exceptions.generator import ComfyError
from content_factory.schemas.cubes.contract import CubeContext, CubeItem
from content_factory.services.cubes import comfy_config, comfy_renew, comfy_stage, comfy_transition
from content_factory.services.cubes._shared import _ServerRef
from content_factory.services.cubes.comfy_stage import (
    _Move,
    _Options,
    _Stage,
    _StageHealth,
    _StagePermanent,
    _StageTimeout,
    _StageTransient,
    _Transition,
)
from content_factory.services.cubes.comfy_transition import (
    DEFAULT_RELOAD_COMMAND,
    apply_transition,
    node_combo_options,
)
from content_factory.services.cubes.server_shell import (
    COMFY_EMBEDDINGS_DIR,
    COMFY_INPUT_DIR,
    COMFY_OUTPUT_DIR,
    ShellTransientError,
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


def test_extract_outputs_of_completion_only_stage_returns_empty_after_history_check() -> None:
    stage = _Stage(graph=_GRAPH, outputs=())
    assert comfy_stage.extract_outputs({"outputs": {"1": _OUTPUT}}, stage) == {}
    with pytest.raises(_StageTransient):
        comfy_stage.extract_outputs({"outputs": {}}, stage)
    with pytest.raises(_StageTransient):
        comfy_stage.extract_outputs({"p1": "bad"}, stage)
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


def test_discover_prompt_scopes_completed_history_to_its_item() -> None:
    fp = comfy_stage.stage_fingerprint(_STAGE, "c1")

    class _Client:
        def __init__(self, queue: Any, history: Any) -> None:
            self._queue = queue
            self._history = history

        def queue(self) -> Any:
            return self._queue

        def history_all(self) -> Any:
            return self._history

    history = {
        "p1": {
            "prompt": [1, "p1", _GRAPH, comfy_stage.item_extra_data("item-1"), []],
            "outputs": {},
        },
        "p2": {
            "prompt": [1, "p2", _GRAPH, comfy_stage.item_extra_data("item-2"), []],
            "outputs": {},
        },
    }
    empty_queue = {"queue_running": [], "queue_pending": []}
    client = _Client(empty_queue, history)
    assert comfy_stage.discover_prompt(client, _STAGE, fp, "c1", set(), item_key="item-1")[:2] == (
        "found",
        "p1",
    )
    assert (
        comfy_stage.discover_prompt(client, _STAGE, fp, "c1", {"p1"}, item_key="item-1")[0]
        == "none"
    )
    foreign = {"p1": history["p1"]}
    assert (
        comfy_stage.discover_prompt(
            _Client(empty_queue, foreign), _STAGE, fp, "c1", set(), item_key="item-2"
        )[0]
        == "none"
    )
    queue = {
        "queue_running": [
            [0, "p3", _GRAPH, comfy_stage.item_extra_data("item-3"), []],
        ]
    }
    assert comfy_stage.discover_prompt(
        _Client(queue, {}), _STAGE, fp, "c1", set(), item_key="item-3"
    )[:2] == ("found", "p3")
    assert (
        comfy_stage.discover_prompt(_Client(queue, {}), _STAGE, fp, "c1", set(), item_key="item-4")[
            0
        ]
        == "none"
    )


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


class _TransitionShell:
    """SSH fake with an in-memory remote file tree."""

    def __init__(
        self,
        files: dict[str, bytes] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.files = dict(files or {})
        self.error = error
        self.moves: list[tuple[str, str]] = []
        self.runs: list[str] = []

    def newest(
        self,
        connection: Any,
        directory: str,
        prefix: str,
        suffix: str,
    ) -> str | None:
        del connection
        if self.error is not None:
            raise self.error
        matches = [
            path
            for path in sorted(self.files)
            if path.startswith(f"{directory}/{prefix}_") and path.endswith(suffix)
        ]
        return matches[-1] if matches else None

    def exists(self, connection: Any, path: str) -> bool:
        del connection
        return path in self.files

    def move(self, connection: Any, source: str, destination: str) -> None:
        del connection
        self.files[destination] = self.files.pop(source)
        self.moves.append((source, destination))

    def run(self, connection: Any, command: str) -> str:
        del connection
        self.runs.append(command)
        return ""


class _InfoClient:
    """ComfyUI fake exposing free and object_info over a fixed file list."""

    def __init__(self, options: list[str] | None = None, error: Exception | None = None) -> None:
        self.options = list(options or [])
        self.error = error
        self.frees = 0
        self.calls: list[str] = []

    def free(self) -> None:
        self.frees += 1

    def object_info(self, node_class: str) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        self.calls.append(node_class)
        input_name = "conditioning_name" if node_class == "ConditioningLoader" else "latent"
        return {"input": {"required": {input_name: [list(self.options)]}}}


class _ReloadClient(_InfoClient):
    """ComfyUI fake whose ``system_stats`` succeeds only after ``ready_at``."""

    def __init__(self, clock: Any, ready_at: float) -> None:
        super().__init__()
        self._clock = clock
        self._ready_at = ready_at
        self.stats_calls = 0

    def system_stats(self) -> dict[str, Any]:
        self.stats_calls += 1
        if self._clock() < self._ready_at:
            raise OSError("connection refused")
        return {"system": {}}


def _transition_ref() -> _ServerRef:
    return _ServerRef(
        contract_id="c1",
        ip="1.2.3.4",
        port=40000,
        ssh_host="1.2.3.4",
        ssh_port=22,
        ssh_key="/keys/c1.key",
    )


def _encode_moves() -> _Transition:
    return _Transition(
        moves=(
            _Move(
                kind="conditioning",
                prefix="h3venc_01",
                destination="h3venc_01.safetensors",
                suffix=".safetensors",
            ),
            _Move(
                kind="latent",
                prefix="h3vlatent_544x960",
                destination="h3vlatent_544x960.latent",
                suffix=".latent",
            ),
        )
    )


def test_parse_transition_maps_artifacts_to_loader_directories() -> None:
    stage = comfy_config._parse_stage(
        {
            "graph": _GRAPH,
            "outputs": {"out": "1"},
            "transition": {
                "conditioning": {
                    "prefix": "h3venc_01",
                    "destination": "h3venc_01.safetensors",
                },
                "latent": {
                    "prefix": "h3vlatent_544x960",
                    "destination": "h3vlatent_544x960.latent",
                },
            },
        },
        1,
    )

    assert "transition" in comfy_config._STAGE_KEYS
    assert stage.transition == _encode_moves()
    conditioning, latent = stage.transition.moves
    assert comfy_transition._destination(conditioning) == (
        f"{COMFY_EMBEDDINGS_DIR}/h3venc_01.safetensors"
    )
    assert comfy_transition._destination(latent) == (f"{COMFY_INPUT_DIR}/h3vlatent_544x960.latent")
    assert comfy_transition._TRANSITION_KINDS == {
        "conditioning": (".safetensors", "ConditioningLoader", "conditioning_name"),
        "latent": (".latent", "LoadLatent", "latent"),
    }


def test_parse_transition_reload_contract_and_invalid_forms() -> None:
    default = comfy_config._parse_transition({"reload": True}, 1)
    custom = comfy_config._parse_transition({"reload": " restart-comfy "}, 1)
    assert default is not None and default.reload is True
    assert default.reload_command == DEFAULT_RELOAD_COMMAND
    assert custom is not None and custom.reload is True
    assert custom.reload_command == "restart-comfy"
    assert comfy_config._parse_transition(None, 1) is None

    for bad in (
        {},
        {"reload": False},
        {"reload": ""},
        {"reload": 1},
        {"reload": "\x00"},
        {"unknown": {}},
        {"conditioning": {"prefix": "a"}},
        {"conditioning": {"prefix": "a", "destination": "a.bin"}},
        {"conditioning": {"prefix": "../a", "destination": "a.safetensors"}},
        {"conditioning": {"prefix": "a", "destination": "dir/a.safetensors"}},
        {"conditioning": {"prefix": "a", "destination": "a.safetensors", "extra": 1}},
        {"latent": {"prefix": "l", "destination": "l.safetensors"}},
        {"latent": "bad"},
    ):
        with pytest.raises(CubePermanentError):
            comfy_config._parse_transition(bad, 1)


def test_parse_stage_rejects_empty_outputs_with_transition() -> None:
    with pytest.raises(CubePermanentError, match="outputs"):
        comfy_config._parse_stage(
            {
                "graph": _GRAPH,
                "outputs": {},
                "transition": {"conditioning": {"prefix": "a", "destination": "a.safetensors"}},
            },
            1,
        )


def test_apply_transition_moves_artifacts_and_verifies_loaders() -> None:
    shell = _TransitionShell(
        {
            f"{COMFY_OUTPUT_DIR}/h3venc_01_00001_.safetensors": b"enc",
            f"{COMFY_OUTPUT_DIR}/h3venc_01_00002_.safetensors": b"new",
            f"{COMFY_OUTPUT_DIR}/h3vlatent_544x960_00001_.latent": b"lat",
        }
    )
    client = _InfoClient(["h3venc_01.safetensors", "h3vlatent_544x960.latent"])

    outcome = apply_transition(_encode_moves(), _transition_ref(), client, shell)

    assert outcome is None
    assert shell.files[f"{COMFY_EMBEDDINGS_DIR}/h3venc_01.safetensors"] == b"new"
    assert shell.files[f"{COMFY_INPUT_DIR}/h3vlatent_544x960.latent"] == b"lat"
    assert client.frees == 1
    assert client.calls == ["ConditioningLoader", "LoadLatent"]
    assert [destination for _source, destination in shell.moves] == [
        f"{COMFY_EMBEDDINGS_DIR}/h3venc_01.safetensors",
        f"{COMFY_INPUT_DIR}/h3vlatent_544x960.latent",
    ]


def test_apply_transition_retries_missing_artifact_and_keeps_destination() -> None:
    shell = _TransitionShell()
    client = _InfoClient()
    outcome = apply_transition(
        _Transition(moves=(_encode_moves().moves[0],)), _transition_ref(), client, shell
    )
    assert outcome is not None
    assert outcome.status.value == "retry"
    assert "output" in outcome.reason
    assert client.frees == 0

    done = comfy_config._parse_stage(
        {
            "graph": _GRAPH,
            "outputs": {"out": "1"},
            "transition": {"conditioning": {"prefix": "a", "destination": "a.safetensors"}},
        },
        1,
    )
    assert done.transition is not None
    shell.files[f"{COMFY_EMBEDDINGS_DIR}/a.safetensors"] = b"done"
    client = _InfoClient(["a.safetensors"])
    assert apply_transition(done.transition, _transition_ref(), client, shell) is None
    assert shell.moves == []


def test_apply_transition_classifies_shell_and_loader_failures() -> None:
    missing = apply_transition(
        _encode_moves(),
        _transition_ref(),
        _InfoClient(),
        _TransitionShell(error=ShellTransientError("ssh не ответил")),
    )
    assert missing is not None and missing.status.value == "retry"
    assert "encode→sample" in missing.reason

    shell = _TransitionShell(
        {
            f"{COMFY_OUTPUT_DIR}/h3venc_01_00001_.safetensors": b"enc",
            f"{COMFY_OUTPUT_DIR}/h3vlatent_544x960_00001_.latent": b"lat",
        }
    )
    not_listed = apply_transition(
        _encode_moves(),
        _transition_ref(),
        _InfoClient(["other.safetensors", "h3vlatent_544x960.latent"]),
        shell,
    )
    assert not_listed is not None and not_listed.status.value == "retry"
    assert "ConditioningLoader" in not_listed.reason

    empty = apply_transition(
        _encode_moves(),
        _transition_ref(),
        _InfoClient([]),
        _TransitionShell(
            {
                f"{COMFY_OUTPUT_DIR}/h3venc_01_00001_.safetensors": b"enc",
                f"{COMFY_OUTPUT_DIR}/h3vlatent_544x960_00001_.latent": b"lat",
            }
        ),
    )
    assert empty is not None and empty.status.value == "retry"


def test_apply_transition_unknown_loader_is_permanent() -> None:
    class _Unknown(_InfoClient):
        def object_info(self, node_class: str) -> dict[str, Any]:
            del node_class
            self.calls.append("unknown")
            return {}

    shell = _TransitionShell({f"{COMFY_OUTPUT_DIR}/h3venc_01_00001_.safetensors": b"enc"})
    outcome = apply_transition(
        _Transition(moves=(_encode_moves().moves[0],)),
        _transition_ref(),
        _Unknown(),
        shell,
    )
    assert outcome is not None
    assert outcome.status.value == "failed"
    assert "не знает узел" in outcome.reason


def test_apply_transition_reload_runs_over_shell_before_loader_check() -> None:
    shell = _TransitionShell()
    client = _InfoClient()
    outcome = apply_transition(
        _Transition(reload=True, reload_command="restart-comfy"),
        _transition_ref(),
        client,
        shell,
    )
    assert outcome is None
    assert shell.runs == ["restart-comfy"]
    assert client.frees == 1
    assert client.calls == []


def test_apply_transition_waits_for_ready_with_backoff_after_reload() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    client = _ReloadClient(clock, ready_at=5.0)
    outcome = apply_transition(
        _Transition(reload=True, reload_command="restart-comfy"),
        _transition_ref(),
        client,
        _TransitionShell(),
        clock=clock,
        sleep=sleep,
        reload_timeout=30.0,
    )

    assert outcome is None
    assert client.stats_calls == 4
    assert sleeps == [1.0, 2.0, 4.0]


def test_apply_transition_returns_retry_when_reload_never_becomes_ready() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    outcome = apply_transition(
        _Transition(reload=True, reload_command="restart-comfy"),
        _transition_ref(),
        _ReloadClient(clock, ready_at=100.0),
        _TransitionShell(),
        clock=clock,
        sleep=sleep,
        reload_timeout=3.0,
    )

    assert outcome is not None
    assert outcome.status.value == "retry"
    assert "не поднялся" in outcome.reason
    assert sleeps == [1.0, 2.0]


def test_apply_transition_fails_permanently_when_health_probe_gets_4xx() -> None:
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    client = _InfoClient()
    client.system_stats = lambda: (_ for _ in ()).throw(  # type: ignore[method-assign]
        ComfyError("ComfyUI: ошибка HTTP 403 после reload")
    )

    outcome = apply_transition(
        _Transition(reload=True, reload_command="restart-comfy"),
        _transition_ref(),
        client,
        _TransitionShell(),
        sleep=sleep,
    )

    assert outcome is not None
    assert outcome.status.value == "failed"
    assert "проверка здоровья после reload" in outcome.reason
    assert "403" in outcome.reason
    assert sleeps == []


def test_apply_transition_skips_reload_when_loaders_already_see_files() -> None:
    shell = _TransitionShell(
        {
            f"{COMFY_EMBEDDINGS_DIR}/h3venc_01.safetensors": b"enc",
            f"{COMFY_INPUT_DIR}/h3vlatent_544x960.latent": b"lat",
        }
    )
    client = _InfoClient(["h3venc_01.safetensors", "h3vlatent_544x960.latent"])

    outcome = apply_transition(
        _Transition(
            moves=_encode_moves().moves,
            reload=True,
            reload_command="restart-comfy",
        ),
        _transition_ref(),
        client,
        shell,
    )

    assert outcome is None
    assert shell.runs == []
    assert client.frees == 0
    assert client.calls == ["ConditioningLoader", "LoadLatent"]


def test_node_combo_options_reads_legacy_v3_and_optional_schemas() -> None:
    assert node_combo_options(
        {"input": {"required": {"conditioning_name": [["a.safetensors"]]}}},
        "conditioning_name",
    ) == ["a.safetensors"]
    assert node_combo_options(
        {"input": {"required": {"latent": ["COMBO", {"options": ["a.latent"]}]}}},
        "latent",
    ) == ["a.latent"]
    assert node_combo_options(
        {"input": {"optional": {"latent": [["b.latent"]]}}},
        "latent",
    ) == ["b.latent"]
    assert node_combo_options({"input": {}}, "latent") == []
    assert node_combo_options({}, "latent") == []


def test_stage_lease_renews_at_interval_and_needs_a_tracker(tmp_path: Path) -> None:
    calls: list[float | None] = []

    class _Lease:
        def allow_renewal(self, contract_id: str, **kwargs: Any) -> bool:
            calls.append(kwargs.get("ttl"))
            return contract_id == "c1"

    tracker = SimpleNamespace(lease=_Lease())
    context = CubeContext(data_dir=tmp_path, work_dir=tmp_path, servers=tracker)
    now = [100.0]
    lease = comfy_renew.StageLease(context, "c1", clock=lambda: now[0], interval=10, ttl=42)

    assert lease.renew(force=True) is True
    now[0] = 105.0
    assert lease.renew() is True
    now[0] = 111.0
    assert lease.renew() is True
    assert calls == [42, 42]

    assert comfy_renew.renew_lease(context, "c1", ttl=7) is True
    assert calls[-1] == 7
    bare = CubeContext(data_dir=tmp_path, work_dir=tmp_path)
    assert comfy_renew.renew_lease(bare, "c1") is True
    lease = comfy_renew.StageLease(bare, "c1", clock=lambda: 0.0)
    assert lease.renew(force=True) is True
    assert lease.on_tick() is None
