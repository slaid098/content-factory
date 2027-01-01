"""Shared stage primitives and ComfyUI history helpers of the comfy cube."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import CubeItem, CubeOutcomeStatus
from content_factory.services.cubes._shared import (
    _ArtifactError,
    _ServerRef,
    is_permanent_comfy_error,
    parse_artifact,
)
from content_factory.services.cubes.seeding import seed_in_range

_MEDIA_KEYS = ("gifs", "videos", "images")
_ITEM_EXTRA_KEY = "content_factory_item"


class _StageTransient(Exception):
    """A temporary stage failure that may submit the graph again."""


class _StagePermanent(Exception):
    """A permanent stage failure such as an HTTP 4xx refusal."""


class _StageTimeout(Exception):
    """A prompt did not produce history within the job timeout."""


class _StageHealth(Exception):
    """The ComfyUI server stopped answering health checks."""


class _StageLeaseLost(Exception):
    """The retained server lease was lost while a stage was running."""


@dataclass(frozen=True, slots=True)
class _Move:
    """One encode artifact moved from ComfyUI output into a loader folder."""

    kind: str
    prefix: str
    destination: str
    suffix: str


@dataclass(frozen=True, slots=True)
class _Transition:
    """Files and an optional reload the next stage needs before it runs."""

    moves: tuple[_Move, ...] = ()
    reload: bool = False
    reload_command: str | None = None


@dataclass(frozen=True, slots=True)
class _SeedTarget:
    """Node input of one stage graph that receives the item seed."""

    node: str
    input: str = "noise_seed"


@dataclass(frozen=True, slots=True)
class _Stage:
    """Validated graph and declared output nodes of one stage."""

    graph: Mapping[str, Any]
    outputs: tuple[tuple[str, str], ...]
    graph_input: str | None = None
    transition: _Transition | None = None
    seed: _SeedTarget | None = None


@dataclass(frozen=True, slots=True)
class _StageOutcome:
    """Result of one stage run."""

    status: CubeOutcomeStatus
    outputs: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    reason: str = ""
    dead: bool = False


@dataclass(frozen=True, slots=True)
class _Options:
    """Runtime retry, timeout and health options of one batch."""

    attempts: int
    job_timeout: float
    health_interval: float
    health_fail_limit: int
    poll_interval: float


def stage_fingerprint(stage: _Stage, contract_id: str) -> str:
    """Hash the stage graph, declared outputs and server contract."""
    return graph_fingerprint(stage.graph, stage, contract_id)


def apply_seed(
    graph: Mapping[str, Any],
    target: _SeedTarget,
    item_key: str,
    index: int,
    *,
    variant_id: str | None = None,
) -> dict[str, Any]:
    """Return a copy of *graph* with the seed of one item written into *target*."""
    node = graph.get(target.node)
    if not isinstance(node, Mapping):
        raise CubePermanentError(f"стадия {index}: узел {target.node!r} для seed не найден")
    inputs = node.get("inputs")
    if not isinstance(inputs, Mapping):
        raise CubePermanentError(f"стадия {index}: у узла {target.node!r} нет inputs для seed")
    seeded = copy.deepcopy(dict(graph))
    seeded[target.node]["inputs"] = {
        **dict(inputs),
        target.input: seed_in_range(item_key, index, variant_id=variant_id),
    }
    return seeded


def graph_fingerprint(graph: object, stage: _Stage, contract_id: str) -> str:
    """Hash an observed server graph against the declared outputs."""
    payload = {
        "contract_id": contract_id,
        "graph": graph,
        "outputs": [list(item) for item in stage.outputs],
    }
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def stage_record(
    state: dict[str, Any],
    ref: _ServerRef,
    stage: _Stage,
    index: int,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Return the comfy bucket, stages map and current stage record."""
    bucket = state.get("comfy")
    if not isinstance(bucket, dict):
        bucket = {}
        state["comfy"] = bucket
    bucket["contract_id"] = ref.contract_id
    stages = bucket.get("stages")
    if not isinstance(stages, dict):
        stages = {}
        bucket["stages"] = stages
    fingerprint = stage_fingerprint(stage, ref.contract_id)
    key = str(index)
    record = stages.get(key)
    if not isinstance(record, dict) or record.get("fingerprint") != fingerprint:
        record = {"fingerprint": fingerprint, "status": "intent", "stage": index}
        stages[key] = record
    return bucket, stages, record


def wait_history(
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    client: Any,
    prompt_id: str,
    options: _Options,
    on_tick: Callable[[], None] | None = None,
) -> Mapping[str, Any]:
    """Poll history and call *on_tick* on every pass before the sleep."""
    started = clock()
    last_health = started
    health_failures = 0
    while True:
        if on_tick is not None:
            on_tick()
        now = clock()
        if now - last_health >= options.health_interval:
            last_health = now
            if health_failed(client):
                health_failures += 1
                if health_failures >= options.health_fail_limit:
                    raise _StageHealth("сервер перестал отвечать")
            else:
                health_failures = 0
        try:
            history = read_history(client, prompt_id)
        except Exception as ex:  # noqa: BLE001 — classify transport failures
            if is_permanent_comfy_error(ex):
                raise _StagePermanent(f"постоянная ошибка ComfyUI: {ex}") from ex
            raise _StageTransient(f"ошибка истории ComfyUI: {ex}") from ex
        if history is not None:
            if not isinstance(history, Mapping) or not history:
                raise _StageTransient("пустая или невалидная история ComfyUI")
            return history
        if clock() - started > options.job_timeout:
            raise _StageTimeout(f"нет результата за {options.job_timeout:g} с")
        sleep(options.poll_interval)


def health_failed(client: Any) -> bool:
    """Return whether one ``/system_stats`` check failed."""
    stats = getattr(client, "system_stats", None)
    if not callable(stats):
        return False
    try:
        stats()
    except Exception:  # noqa: BLE001 — any health error counts as a failure
        return True
    return False


def read_history(client: Any, prompt_id: str) -> object | None:
    """Read one prompt history via ``history`` or the full history payload."""
    history_fn = getattr(client, "history", None)
    if callable(history_fn):
        result: object | None = history_fn(prompt_id)
        return result
    all_fn = getattr(client, "history_all", None)
    if callable(all_fn):
        payload = all_fn()
        if isinstance(payload, Mapping):
            return payload.get(prompt_id)
    return None


def graph_like(value: object) -> Mapping[str, Any] | None:
    """Return *value* when it looks like a ComfyUI API graph mapping."""
    if not isinstance(value, Mapping) or not value:
        return None
    for node in value.values():
        if isinstance(node, Mapping) and "class_type" in node:
            return value
    return value if all(isinstance(key, str) for key in value) else None


def entry_prompt_id(entry: object) -> str | None:
    """Extract a prompt id from a ComfyUI queue item or mapping."""
    if isinstance(entry, Mapping):
        raw = entry.get("prompt_id", entry.get("id"))
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        prompt = entry.get("prompt")
        if (
            isinstance(prompt, Sequence)
            and not isinstance(prompt, str | bytes)
            and len(prompt) > 1
            and isinstance(prompt[1], str)
            and prompt[1].strip()
        ):
            return prompt[1].strip()
        return None
    if isinstance(entry, Sequence) and not isinstance(entry, str | bytes):
        if len(entry) > 1 and isinstance(entry[1], str) and entry[1].strip():
            return entry[1].strip()
        for value in entry:
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def entry_graph(entry: object) -> object | None:
    """Extract an API graph from a ComfyUI queue/history entry if present."""
    if isinstance(entry, Mapping):
        raw = entry.get("prompt", entry.get("graph"))
        if isinstance(raw, Mapping):
            return graph_like(raw)
        if (
            isinstance(raw, Sequence)
            and not isinstance(raw, str | bytes)
            and len(raw) > 2
            and isinstance(raw[2], Mapping)
        ):
            return graph_like(raw[2])
        return None
    if (
        isinstance(entry, Sequence)
        and not isinstance(entry, str | bytes)
        and len(entry) > 2
        and isinstance(entry[2], Mapping)
    ):
        return graph_like(entry[2])
    return None


def entry_extra_data(entry: object) -> dict[str, Any] | None:
    """Extract the ``extra_data`` mapping of a ComfyUI queue or history entry."""
    raw: object = None
    if isinstance(entry, Mapping):
        prompt = entry.get("prompt")
        if isinstance(prompt, Sequence) and not isinstance(prompt, str | bytes):
            if len(prompt) > 3:
                raw = prompt[3]
        elif "extra_data" in entry:
            raw = entry.get("extra_data")
    elif isinstance(entry, Sequence) and not isinstance(entry, str | bytes) and len(entry) > 3:
        raw = entry[3]
    if not isinstance(raw, Mapping):
        return None
    return {str(key): value for key, value in raw.items()}


def item_extra_data(item_key: str) -> dict[str, str]:
    """Build the ``extra_data`` marker binding a prompt to one cube item."""
    return {_ITEM_EXTRA_KEY: item_key}


def entry_owns_item(entry: object, item_key: str) -> bool:
    """Return whether a queue or history entry belongs to *item_key*."""
    extra = entry_extra_data(entry)
    return extra is not None and extra.get(_ITEM_EXTRA_KEY) == item_key


def state_prompts(item: CubeItem) -> set[str]:
    """Return prompt ids already recorded in the durable state of *item*."""
    raw_state = getattr(item, "state", None)
    result: set[str] = set()
    if not isinstance(raw_state, Mapping):
        return result
    bucket = raw_state.get("comfy")
    if not isinstance(bucket, Mapping):
        return result
    stages = bucket.get("stages")
    if not isinstance(stages, Mapping):
        return result
    for record in stages.values():
        if isinstance(record, Mapping):
            prompt_id = record.get("prompt_id")
            if isinstance(prompt_id, str) and prompt_id.strip():
                result.add(prompt_id.strip())
    return result


def extract_outputs(
    history: Mapping[str, Any],
    stage: _Stage,
) -> dict[str, dict[str, Any]]:
    """Take each declared node's first output file and validate its structure."""
    raw_outputs = history.get("outputs")
    if not isinstance(raw_outputs, Mapping):
        wrapped = _wrapped_outputs(history)
        if wrapped is None:
            raise _StageTransient("в истории ComfyUI нет outputs")
        raw_outputs = wrapped
    if not raw_outputs:
        raise _StageTransient("в истории ComfyUI пустой outputs")
    if not stage.outputs:
        return {}
    normalized = {str(key): value for key, value in raw_outputs.items()}
    extracted: dict[str, dict[str, Any]] = {}
    for name, node_id in stage.outputs:
        node_output = normalized.get(node_id)
        if not isinstance(node_output, Mapping):
            raise _StageTransient(f"в истории нет объявленного узла {node_id!r}")
        raw_file = _first_file(node_output, name)
        try:
            artifact = parse_artifact(
                raw_file,
                require_output=True,
                allow_defaults=True,
            )
        except _ArtifactError as ex:
            raise _StageTransient(f"невалидный выход {name!r}: {ex}") from ex
        extracted[name] = artifact.as_dict()
    return extracted


def _wrapped_outputs(history: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Unwrap a raw ``{prompt_id: {outputs: ...}}`` history payload when present."""
    if len(history) != 1:
        return None
    item = next(iter(history.values()))
    if not isinstance(item, Mapping):
        return None
    outputs = item.get("outputs")
    return outputs if isinstance(outputs, Mapping) else None


def _first_file(node_output: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """Return the first file mapping of ``gifs``/``videos``/``images``."""
    for key in _MEDIA_KEYS:
        files = node_output.get(key)
        if not isinstance(files, list) or not files:
            continue
        first = files[0]
        if not isinstance(first, Mapping):
            raise _StageTransient(f"битая ссылка на выход {name!r}")
        return first
    raise _StageTransient(f"нет файла объявленного выхода {name!r}")


def discover_prompt(
    client: Any,
    stage: _Stage,
    stage_fp: str,
    contract_id: str,
    taken: set[str],
    *,
    item_key: str | None = None,
) -> tuple[str, str | None, bool | None]:
    """Look for an own in-flight or completed prompt without submitting."""
    queue_fn = getattr(client, "queue", None)
    history_fn = getattr(client, "history_all", None)
    if not callable(queue_fn) and not callable(history_fn):
        return "none", None, False
    errors: list[tuple[bool, str]] = []
    if callable(queue_fn):
        try:
            payload = queue_fn()
        except Exception as ex:  # noqa: BLE001 — classify queue lookup
            if is_permanent_comfy_error(ex):
                return "permanent", f"{type(ex).__name__}: {ex}", None
            errors.append((False, f"{type(ex).__name__}: {ex}"))
        else:
            found = queue_candidate(payload, stage, contract_id, taken, item_key=item_key)
            if found is not None:
                prompt_id, matched = found
                return "found", prompt_id, not matched
    if callable(history_fn):
        try:
            history_payload = history_fn()
        except Exception as ex:  # noqa: BLE001 — classify history lookup
            if is_permanent_comfy_error(ex):
                return "permanent", f"{type(ex).__name__}: {ex}", None
            errors.append((False, f"{type(ex).__name__}: {ex}"))
        else:
            found = history_candidate(
                history_payload,
                stage,
                contract_id,
                stage_fp,
                taken,
                item_key=item_key,
            )
            if found is not None:
                prompt_id, matched = found
                return "found", prompt_id, not matched
    if errors:
        return "transient", errors[-1][1], None
    return "none", None, False


def queue_candidate(
    payload: object,
    stage: _Stage,
    contract_id: str,
    taken: set[str],
    *,
    item_key: str | None = None,
) -> tuple[str, bool] | None:
    """Return a prompt id from a ComfyUI queue payload and graph match."""
    if not isinstance(payload, Mapping):
        return None
    entries: list[object] = []
    for key in ("queue_running", "queue_pending"):
        raw = payload.get(key)
        if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
            entries.extend(raw)
    expected = stage_fingerprint(stage, contract_id)
    for entry in entries:
        prompt_id = entry_prompt_id(entry)
        if prompt_id is None or prompt_id in taken:
            continue
        if item_key is not None and not entry_owns_item(entry, item_key):
            continue
        graph = entry_graph(entry)
        if graph is None:
            continue
        if graph_fingerprint(graph, stage, contract_id) == expected:
            return prompt_id, True
    return None


def history_candidate(
    payload: object,
    stage: _Stage,
    contract_id: str,
    stage_fp: str,
    taken: set[str],
    *,
    item_key: str | None = None,
) -> tuple[str, bool] | None:
    """Return a completed prompt id from a full history payload."""
    if not isinstance(payload, Mapping):
        return None
    for raw_id, entry in payload.items():
        prompt_id = str(raw_id).strip()
        if not prompt_id or prompt_id in taken or not isinstance(entry, Mapping):
            continue
        if item_key is not None and not entry_owns_item(entry, item_key):
            continue
        graph = entry_graph(entry)
        if graph is None:
            continue
        if graph_fingerprint(graph, stage, contract_id) == stage_fp:
            return prompt_id, True
    return None


def prompt_trace(client: Any, prompt_id: str) -> str:
    """Classify whether a known prompt still has a server trace."""
    queue_fn = getattr(client, "queue", None)
    history_fn = getattr(client, "history_all", None)
    checked = False
    if callable(queue_fn):
        try:
            payload = queue_fn()
        except Exception as ex:  # noqa: BLE001 — classify queue lookup
            if is_permanent_comfy_error(ex):
                return "permanent"
            return "transient"
        checked = True
        if isinstance(payload, Mapping):
            for key in ("queue_running", "queue_pending"):
                raw = payload.get(key)
                if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
                    for entry in raw:
                        if entry_prompt_id(entry) == prompt_id:
                            return "present"
    if callable(history_fn):
        try:
            payload = history_fn()
        except Exception as ex:  # noqa: BLE001 — classify history lookup
            if is_permanent_comfy_error(ex):
                return "permanent"
            return "transient"
        checked = True
        if isinstance(payload, Mapping) and prompt_id in payload:
            return "present"
    elif callable(getattr(client, "history", None)):
        try:
            entry = client.history(prompt_id)
        except Exception as ex:  # noqa: BLE001 — classify history lookup
            if is_permanent_comfy_error(ex):
                return "permanent"
            return "transient"
        checked = True
        if entry:
            return "present"
    return "absent" if checked else "unknown"


__all__ = [
    "_Move",
    "_Options",
    "_SeedTarget",
    "_Stage",
    "_StageHealth",
    "_StageLeaseLost",
    "_StageOutcome",
    "_StagePermanent",
    "_StageTimeout",
    "_StageTransient",
    "_Transition",
    "apply_seed",
    "discover_prompt",
    "entry_extra_data",
    "entry_graph",
    "entry_owns_item",
    "entry_prompt_id",
    "extract_outputs",
    "graph_fingerprint",
    "graph_like",
    "health_failed",
    "history_candidate",
    "item_extra_data",
    "prompt_trace",
    "queue_candidate",
    "read_history",
    "stage_fingerprint",
    "stage_record",
    "state_prompts",
    "wait_history",
]
