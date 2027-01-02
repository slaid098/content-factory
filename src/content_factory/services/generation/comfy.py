"""Per-video ComfyUI jobs: workflow injection, history polling and download.

One generated video needs two prompts on the ComfyUI server. The encode graph
turns the variant prompt and the video length into keyed conditioning and
latent files; the sample graph turns those files into the keyed video. Each
workflow is a deep copy of the supplier graph with the seed, the length and
the video key written in, so two queued prompts never share files.

The module speaks to the server through the transport client of the generator
capsule. Every function is stateless and leaves timing decisions to the flow:
the queue polls :func:`read_job`, the downloader calls :func:`wait_output` and
:func:`download_output`, and a lost prompt is reported instead of guessed.
"""

from __future__ import annotations

import copy
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.generator import ComfyError
from content_factory.schemas.generation.job_state import JobState
from content_factory.schemas.generation.supplier_data import (
    SupplierData,
    SupplierGraph,
    SupplierVariant,
)
from content_factory.schemas.generation.video_workflows import VideoWorkflows
from content_factory.schemas.steps.settings import is_safe_step_id
from content_factory.services.generator import OutputFile

KEY_PLACEHOLDER = "{key}"
LENGTH_MIN = 108
LENGTH_MAX = 132
SEED_MIN = 1
SEED_MAX = 2**48 - 1

JOB_RUNNING = "running"
JOB_SUCCESS = "success"
JOB_ERROR = "error"
JOB_LOST = "lost"

_POLL_INTERVAL = 2.0
_MISSING_LIMIT = 2
_MEDIA_KEYS = ("videos", "gifs", "images")
_QUEUE_KEYS = ("queue_running", "queue_pending")
_ERROR_LIMIT = 500


class _ComfyJobs(Protocol):
    """ComfyUI operations a generation job needs."""

    def system_stats(self) -> dict[str, Any]:
        """Return the health payload of ``/system_stats``."""
        ...

    def submit(self, workflow: dict[str, Any]) -> str:
        """Queue a workflow and return its prompt id."""
        ...

    def history(self, prompt_id: str) -> dict[str, Any] | None:
        """Return the finished history item or ``None`` while running."""
        ...

    def queue(self) -> dict[str, Any]:
        """Return the current ``/queue`` payload."""
        ...

    def download_to(self, output: OutputFile, destination: Path) -> int:
        """Stream one produced file into *destination* and return its size."""
        ...


def check_health(client: _ComfyJobs) -> None:
    """Ask ``/system_stats`` and let a failure surface as :class:`ComfyError`."""
    client.system_stats()


def build_workflows(
    data: SupplierData,
    *,
    variant_id: str,
    key: str,
    seed: int,
    length_frames: int,
) -> VideoWorkflows:
    """Build the encode and sample workflows of one video.

    Args:
        data: Validated supplier data with the graphs and node references.
        variant_id: Variant that supplies the prompt and the sample graph.
        key: Video key id written into every ``{key}`` name.
        seed: Video seed written into ``noise_seed`` of the sample graph.
        length_frames: Video length in frames, 108..132.

    Returns:
        Deep copies of both graphs, safe to queue next to another video.

    Raises:
        SupplierError: The supplier has no such variant.
        ComfyError: A graph has no node the supplier data refers to.
        ValueError: The key, seed or length is outside its contract.
    """
    variant = _variant(data, variant_id)
    video_key = _key(key)
    length = _bounded(length_frames, LENGTH_MIN, LENGTH_MAX, "length_frames")
    seed_value = _bounded(seed, SEED_MIN, SEED_MAX, "seed")
    encode = _keyed_graph(data.comfy.encode_graph, video_key)
    _write(encode, data.comfy.prompt_node, {"prompt": variant.prompt, "length": length})
    sample = _keyed_graph(variant.graph, video_key)
    _write(sample, data.comfy.seed_node, {"noise_seed": seed_value})
    _require_key(sample, data.comfy.output_node, video_key)
    return VideoWorkflows(encode=encode, sample=sample)


def submit_workflow(client: _ComfyJobs, workflow: dict[str, Any]) -> str:
    """Queue one per-video workflow and return its prompt id."""
    return client.submit(workflow)


def read_job(client: _ComfyJobs, prompt_id: str, *, output_node: str) -> JobState:
    """Read the state of one prompt from history and queue.

    A finished prompt without a file at *output_node* is still ``success``:
    the encode prompt has no video output. Only an explicit history error is
    ``error``; a prompt that is neither in history nor in the queue is
    ``lost`` so the caller can requeue it instead of waiting forever.
    """
    item = client.history(prompt_id)
    if item is not None:
        return _history_state(item, prompt_id, output_node)
    if _queued(client.queue(), prompt_id):
        return JobState(JOB_RUNNING)
    return JobState(JOB_LOST)


def wait_output(
    client: _ComfyJobs,
    prompt_id: str,
    *,
    output_node: str,
    timeout: float,
    interval: float = _POLL_INTERVAL,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> OutputFile:
    """Wait for the finished prompt and return its video output.

    Raises:
        ComfyError: The prompt failed, disappeared, timed out or finished
            without a file at *output_node*.
        ValueError: The timeout is not positive.
    """
    if timeout <= 0:
        raise ValueError("timeout должен быть положительным")
    started = clock()
    missing = 0
    while True:
        state = read_job(client, prompt_id, output_node=output_node)
        if state.status == JOB_SUCCESS:
            if state.output is None:
                raise ComfyError(f"задача {prompt_id} завершилась без файла результата")
            return state.output
        if state.status == JOB_ERROR:
            raise ComfyError(state.reason)
        missing = missing + 1 if state.status == JOB_LOST else 0
        if missing >= _MISSING_LIMIT:
            raise ComfyError(f"задача {prompt_id} пропала из очереди ComfyUI")
        if clock() - started >= timeout:
            raise ComfyError(f"задача {prompt_id} не завершилась за {timeout:g} с")
        sleep(interval)


def download_output(client: _ComfyJobs, output: OutputFile, destination: Path) -> int:
    """Stream the output file into *destination* and return its verified size."""
    return client.download_to(output, destination)


def _variant(data: SupplierData, variant_id: str) -> SupplierVariant:
    """Return the requested variant or reject an unknown id."""
    for variant in data.variants:
        if variant.id == variant_id:
            return variant
    raise SupplierError(f"у поставщика {data.supplier_id} нет варианта {variant_id}")


def _key(value: str) -> str:
    """Return the key after checking it is a safe file-name component."""
    text = value.strip() if isinstance(value, str) else ""
    if not is_safe_step_id(text):
        raise ValueError(f"недопустимый ключ ролика: {value!r}")
    return text


def _bounded(value: object, low: int, high: int, field: str) -> int:
    """Return an integer inside *low*..*high* or reject it."""
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{field} должен лежать в {low}..{high}: {value!r}")
    return value


def _keyed_graph(graph: SupplierGraph, key: str) -> dict[str, Any]:
    """Deep copy a graph with every ``{key}`` replaced by the video key."""
    document: dict[str, Any] = copy.deepcopy(dict(graph.document))
    replaced: dict[str, Any] = _replace_key(document, key)
    return replaced


def _replace_key(value: Any, key: str) -> Any:
    """Return *value* with the key placeholder replaced inside every string."""
    if isinstance(value, str):
        return value.replace(KEY_PLACEHOLDER, key)
    if isinstance(value, list):
        return [_replace_key(item, key) for item in value]
    if isinstance(value, dict):
        return {name: _replace_key(item, key) for name, item in value.items()}
    return value


def _write(document: dict[str, Any], node_id: str, values: Mapping[str, Any]) -> None:
    """Write inputs of one graph node, keeping the other inputs intact."""
    node = document.get(node_id)
    if not isinstance(node, dict):
        raise ComfyError(f"в workflow нет узла {node_id}")
    inputs = node.get("inputs")
    node["inputs"] = {**(inputs if isinstance(inputs, Mapping) else {}), **values}


def _require_key(document: Mapping[str, Any], node_id: str, key: str) -> None:
    """Reject a workflow whose output node still lacks the video key."""
    node = document.get(node_id)
    inputs = node.get("inputs") if isinstance(node, Mapping) else None
    prefix = inputs.get("filename_prefix") if isinstance(inputs, Mapping) else None
    if not isinstance(prefix, str) or key not in prefix:
        raise ComfyError(f"имя выхода узла {node_id} не содержит ключ ролика {key}")


def _history_state(item: Mapping[str, Any], prompt_id: str, output_node: str) -> JobState:
    """Turn one finished history item into a success or error state."""
    status = item.get("status")
    if isinstance(status, Mapping) and status.get("status_str") == "error":
        return JobState(JOB_ERROR, reason=_history_error(prompt_id, status))
    return JobState(JOB_SUCCESS, output=_output_file(item, output_node))


def _history_error(prompt_id: str, status: Mapping[str, Any]) -> str:
    """Take the execution error of a failed prompt into one short message."""
    messages = status.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if (
                isinstance(message, list | tuple)
                and len(message) == 2
                and message[0] == "execution_error"
                and isinstance(message[1], Mapping)
            ):
                text = message[1].get("exception_message")
                if isinstance(text, str) and text.strip():
                    return f"ComfyUI не выполнил задачу {prompt_id}: {text.strip()[:_ERROR_LIMIT]}"
    return f"ComfyUI не выполнил задачу {prompt_id}"


def _output_file(history: Mapping[str, Any], output_node: str) -> OutputFile | None:
    """Return the first video file of the declared output node."""
    outputs = history.get("outputs")
    if not isinstance(outputs, Mapping):
        return None
    node = outputs.get(str(output_node))
    if not isinstance(node, Mapping):
        return None
    for media in _MEDIA_KEYS:
        files = node.get(media)
        if not isinstance(files, list) or not files:
            continue
        first = files[0]
        if not isinstance(first, Mapping):
            continue
        filename = first.get("filename")
        if not isinstance(filename, str) or not filename.strip():
            continue
        subfolder = first.get("subfolder")
        folder_type = first.get("type")
        return OutputFile(
            filename=filename.strip(),
            subfolder=subfolder if isinstance(subfolder, str) else "",
            folder_type=folder_type if isinstance(folder_type, str) and folder_type else "output",
        )
    return None


def _queued(payload: Mapping[str, Any], prompt_id: str) -> bool:
    """Return whether ``/queue`` still holds the prompt in either lane."""
    for name in _QUEUE_KEYS:
        entries = payload.get(name)
        if not isinstance(entries, list):
            continue
        if any(_entry_prompt_id(entry) == prompt_id for entry in entries):
            return True
    return False


def _entry_prompt_id(entry: object) -> str | None:
    """Extract the prompt id of one ``/queue`` entry in either format."""
    if isinstance(entry, Mapping):
        value = entry.get("prompt_id")
        return value if isinstance(value, str) else None
    if isinstance(entry, list | tuple) and len(entry) > 1:
        value = entry[1]
        return value if isinstance(value, str) else None
    return None


__all__ = [
    "JOB_ERROR",
    "JOB_LOST",
    "JOB_RUNNING",
    "JOB_SUCCESS",
    "KEY_PLACEHOLDER",
    "LENGTH_MAX",
    "LENGTH_MIN",
    "SEED_MAX",
    "SEED_MIN",
    "JobState",
    "VideoWorkflows",
    "build_workflows",
    "check_health",
    "download_output",
    "read_job",
    "submit_workflow",
    "wait_output",
]
