"""Per-video ComfyUI jobs: workflow builders, history polling and download."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.generator import ComfyError
from content_factory.schemas.generation.supplier_data import SupplierData
from content_factory.schemas.generator.server import ServerConnection
from content_factory.services.generation import comfy
from content_factory.services.generation.supplier_data import load_supplier_data
from content_factory.services.generator import ComfyClient, OutputFile

_ROOT = Path(__file__).parents[3]
_FIXTURE = _ROOT / "tests/integration/flows/fixtures/h3_video"
_KEY = "0123456789ab"
_OTHER_KEY = "ba9876543210"
_SEED = 123456
_LENGTH = 120


@pytest.fixture(scope="module")
def data() -> SupplierData:
    """Load the hermetic h3_video supplier data of the unit tests."""
    return load_supplier_data(_FIXTURE, "h3_video")


def _workflows(
    data: SupplierData,
    *,
    variant_id: str = "shy",
    key: str = _KEY,
    seed: int = _SEED,
    length_frames: int = _LENGTH,
) -> comfy.VideoWorkflows:
    """Build the pair of per-video workflows with the default test values."""
    return comfy.build_workflows(
        data,
        variant_id=variant_id,
        key=key,
        seed=seed,
        length_frames=length_frames,
    )


def test_encode_workflow_keeps_prompt_length_and_keyed_names(data: SupplierData) -> None:
    workflows = _workflows(data)
    encode = workflows.encode
    variant = data.variants[0]

    assert encode["2"]["inputs"]["prompt"] == variant.prompt
    assert encode["2"]["inputs"]["length"] == _LENGTH
    assert encode["4"]["inputs"]["filename_prefix"] == f"h3venc_{_KEY}"
    assert encode["5"]["inputs"]["filename_prefix"] == f"h3vlatent_{_KEY}"


def test_sample_workflow_keeps_seed_and_keyed_names(data: SupplierData) -> None:
    workflows = _workflows(data)
    sample = workflows.sample

    assert sample["7"]["inputs"]["noise_seed"] == _SEED
    assert sample["3"]["inputs"]["conditioning_name"] == f"h3venc_{_KEY}.safetensors"
    assert sample["5"]["inputs"]["latent"] == f"h3vlatent_{_KEY}.latent"
    assert sample["15"]["inputs"]["filename_prefix"] == f"h3v_{_KEY}"


def test_two_videos_never_share_output_names(data: SupplierData) -> None:
    first = _workflows(data, key=_KEY)
    second = _workflows(data, key=_OTHER_KEY)

    assert (
        first.sample["15"]["inputs"]["filename_prefix"]
        != (second.sample["15"]["inputs"]["filename_prefix"])
    )
    assert (
        first.encode["4"]["inputs"]["filename_prefix"]
        != (second.encode["4"]["inputs"]["filename_prefix"])
    )
    assert "{key}" not in json.dumps(first.encode)
    assert "{key}" not in json.dumps(first.sample)


def test_workflow_build_does_not_mutate_the_supplier_graph(data: SupplierData) -> None:
    template = data.variants[0].graph.document["15"]["inputs"]["filename_prefix"]

    _workflows(data)

    assert data.variants[0].graph.document["15"]["inputs"]["filename_prefix"] == template
    assert template == "h3v_{key}"


@pytest.mark.parametrize("length", [comfy.LENGTH_MIN, comfy.LENGTH_MAX])
def test_length_boundaries_are_accepted(data: SupplierData, length: int) -> None:
    workflows = _workflows(data, length_frames=length)

    assert workflows.encode["2"]["inputs"]["length"] == length


@pytest.mark.parametrize("length", [comfy.LENGTH_MIN - 1, comfy.LENGTH_MAX + 1, 0])
def test_length_outside_the_jitter_range_is_rejected(data: SupplierData, length: int) -> None:
    with pytest.raises(ValueError, match="length_frames"):
        _workflows(data, length_frames=length)


@pytest.mark.parametrize("seed", [comfy.SEED_MIN - 1, comfy.SEED_MAX + 1])
def test_seed_outside_the_contract_is_rejected(data: SupplierData, seed: int) -> None:
    with pytest.raises(ValueError, match="seed"):
        _workflows(data, seed=seed)


@pytest.mark.parametrize("key", ["", " ", "../escape", "UPPER", "with space"])
def test_unsafe_video_key_is_rejected(data: SupplierData, key: str) -> None:
    with pytest.raises(ValueError, match="ключ"):
        _workflows(data, key=key)


def test_unknown_variant_is_rejected(data: SupplierData) -> None:
    with pytest.raises(SupplierError, match="нет варианта missing"):
        _workflows(data, variant_id="missing")


def test_missing_seed_node_is_rejected(data: SupplierData) -> None:
    broken = replace(data, comfy=replace(data.comfy, seed_node="99"))

    with pytest.raises(ComfyError, match="нет узла 99"):
        _workflows(broken)


def test_missing_prompt_node_is_rejected(data: SupplierData) -> None:
    broken = replace(data, comfy=replace(data.comfy, prompt_node="99"))

    with pytest.raises(ComfyError, match="нет узла 99"):
        _workflows(broken)


def test_output_node_without_key_is_rejected(data: SupplierData) -> None:
    broken = replace(data, comfy=replace(data.comfy, output_node="14"))

    with pytest.raises(ComfyError, match="не содержит ключ"):
        _workflows(broken)


def _connection() -> ServerConnection:
    """Build the address of the fake ComfyUI server."""
    return ServerConnection(
        contract_id="c1", ip="127.0.0.1", port=8188, gpu="RTX 5090", image="img"
    )


@contextmanager
def _opened(handler: Callable[[httpx.Request], httpx.Response]) -> Iterator[ComfyClient]:
    """Open a ComfyUI client over a hermetic HTTP transport."""
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        yield ComfyClient(_connection(), client=http)


def _history_item(
    *,
    status: str = "success",
    messages: list[Any] | None = None,
    filename: str | None = "h3v_0123456789ab.mp4",
    media: str = "videos",
) -> dict[str, Any]:
    """Build one finished ComfyUI history item with an optional video file."""
    outputs: dict[str, Any] = {}
    if filename is not None:
        outputs["15"] = {media: [{"filename": filename, "subfolder": "", "type": "output"}]}
    return {"status": {"status_str": status, "messages": messages or []}, "outputs": outputs}


def _route(
    *,
    history: Callable[[httpx.Request], httpx.Response] | None = None,
    queue: Callable[[httpx.Request], httpx.Response] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """Dispatch history and queue requests of one fake server."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/history/"):
            if history is None:
                return httpx.Response(200, json={})
            return history(request)
        if request.url.path == "/queue":
            if queue is None:
                return httpx.Response(200, json={"queue_running": [], "queue_pending": []})
            return queue(request)
        return httpx.Response(404)

    return handle


def test_health_reads_system_stats() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/system_stats"
        return httpx.Response(200, json={"system": {"os": "posix"}})

    with _opened(handler) as client:
        comfy.check_health(client)


def test_health_failure_is_a_comfy_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    with _opened(handler) as client, pytest.raises(ComfyError, match="проверка здоровья"):
        comfy.check_health(client)


def test_submit_returns_prompt_id() -> None:
    workflow = {"1": {"class_type": "RandomNoise", "inputs": {}}}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/prompt"
        assert json.loads(request.content) == {"prompt": workflow}
        return httpx.Response(200, json={"prompt_id": "p-1"})

    with _opened(handler) as client:
        assert comfy.submit_workflow(client, workflow) == "p-1"


def test_read_job_success_returns_the_video_file() -> None:
    def history(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/history/p-1"
        return httpx.Response(200, json={"p-1": _history_item()})

    with _opened(_route(history=history)) as client:
        state = comfy.read_job(client, "p-1", output_node="15")

    assert state.status == comfy.JOB_SUCCESS
    assert state.output == OutputFile("h3v_0123456789ab.mp4")


@pytest.mark.parametrize("media", ["gifs", "images"])
def test_read_job_accepts_every_media_lane(media: str) -> None:
    def history(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"p-1": _history_item(media=media)})

    with _opened(_route(history=history)) as client:
        state = comfy.read_job(client, "p-1", output_node="15")

    assert state.status == comfy.JOB_SUCCESS
    assert state.output is not None
    assert state.output.filename == "h3v_0123456789ab.mp4"


def test_read_job_ignores_malformed_outputs() -> None:
    item = {
        "status": {"status_str": "success"},
        "outputs": {
            "15": {
                "videos": ["broken"],
                "gifs": [{"filename": ""}],
                "images": [],
            }
        },
    }
    item["outputs"]["14"] = "not-a-node"

    def history(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"p-1": item})

    with _opened(_route(history=history)) as client:
        state = comfy.read_job(client, "p-1", output_node="15")

    assert state.status == comfy.JOB_SUCCESS
    assert state.output is None


def test_read_job_success_without_output_keeps_the_encode_step() -> None:
    def history(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"p-1": _history_item(filename=None)})

    with _opened(_route(history=history)) as client:
        state = comfy.read_job(client, "p-1", output_node="15")

    assert state.status == comfy.JOB_SUCCESS
    assert state.output is None


def test_read_job_error_carries_the_execution_message() -> None:
    messages = [["execution_error", {"exception_message": "CUDA out of memory"}]]

    def history(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"p-1": _history_item(status="error", messages=messages)})

    with _opened(_route(history=history)) as client:
        state = comfy.read_job(client, "p-1", output_node="15")

    assert state.status == comfy.JOB_ERROR
    assert "CUDA out of memory" in state.reason


def test_read_job_error_without_a_message_keeps_the_prompt_id() -> None:
    def history(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"p-1": _history_item(status="error")})

    with _opened(_route(history=history)) as client:
        state = comfy.read_job(client, "p-1", output_node="15")

    assert state.status == comfy.JOB_ERROR
    assert "p-1" in state.reason


@pytest.mark.parametrize(
    "queue",
    [
        {"queue_running": [[0, "p-1", {}, {}, []]], "queue_pending": []},
        {"queue_running": [], "queue_pending": [[1, "p-1", {}, {}, []]]},
        {"queue_running": [{"prompt_id": "p-1"}], "queue_pending": []},
    ],
)
def test_read_job_running_while_the_prompt_is_queued(queue: dict[str, Any]) -> None:
    def queue_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=queue)

    with _opened(_route(queue=queue_handler)) as client:
        state = comfy.read_job(client, "p-1", output_node="15")

    assert state.status == comfy.JOB_RUNNING


def test_read_job_lost_when_history_and_queue_are_silent() -> None:
    with _opened(_route()) as client:
        state = comfy.read_job(client, "p-1", output_node="15")

    assert state.status == comfy.JOB_LOST


def test_read_job_ignores_malformed_queue_entries() -> None:
    def queue(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "queue_running": [None, [], {"prompt_id": "other"}, [0]],
                "queue_pending": "not-a-list",
            },
        )

    with _opened(_route(queue=queue)) as client:
        state = comfy.read_job(client, "p-1", output_node="15")

    assert state.status == comfy.JOB_LOST


def test_wait_output_returns_the_finished_file() -> None:
    def history(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"p-1": _history_item()})

    with _opened(_route(history=history)) as client:
        output = comfy.wait_output(client, "p-1", output_node="15", timeout=10)

    assert output.filename == "h3v_0123456789ab.mp4"


def test_wait_output_rejects_success_without_a_file() -> None:
    def history(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"p-1": _history_item(filename=None)})

    with (
        _opened(_route(history=history)) as client,
        pytest.raises(ComfyError, match="без файла результата"),
    ):
        comfy.wait_output(client, "p-1", output_node="15", timeout=10)


def test_wait_output_raises_the_history_error() -> None:
    messages = [["execution_error", {"exception_message": "OOM"}]]

    def history(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"p-1": _history_item(status="error", messages=messages)})

    with _opened(_route(history=history)) as client, pytest.raises(ComfyError, match="OOM"):
        comfy.wait_output(client, "p-1", output_node="15", timeout=10)


def test_wait_output_gives_up_when_the_prompt_disappears() -> None:
    with _opened(_route()) as client, pytest.raises(ComfyError, match="пропала из очереди"):
        comfy.wait_output(client, "p-1", output_node="15", timeout=100, sleep=lambda _: None)


def test_wait_output_times_out_while_the_prompt_runs() -> None:
    now = [0.0]

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    def queue(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"queue_running": [[0, "p-1", {}, {}, []]]})

    with (
        _opened(_route(queue=queue)) as client,
        pytest.raises(ComfyError, match="не завершилась за 5"),
    ):
        comfy.wait_output(
            client,
            "p-1",
            output_node="15",
            timeout=5,
            interval=2,
            clock=clock,
            sleep=sleep,
        )


def test_wait_output_rejects_a_non_positive_timeout() -> None:
    with _opened(_route()) as client, pytest.raises(ValueError, match="timeout"):
        comfy.wait_output(client, "p-1", output_node="15", timeout=0)


def test_download_streams_the_view_body_into_the_destination(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/view"
        assert request.url.params["filename"] == "h3v_0123456789ab.mp4"
        return httpx.Response(200, content=b"video-bytes")

    destination = tmp_path / "h3v_0123456789ab.mp4"
    with _opened(handler) as client:
        size = comfy.download_output(client, OutputFile("h3v_0123456789ab.mp4"), destination)

    assert size == len(b"video-bytes")
    assert destination.read_bytes() == b"video-bytes"
    assert not destination.with_name(f"{destination.name}.part").exists()


def test_download_rejects_a_short_body(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-length": "50"}, content=b"short")

    destination = tmp_path / "video.mp4"
    with _opened(handler) as client, pytest.raises(ComfyError, match="скачивание результата"):
        comfy.download_output(client, OutputFile("video.mp4"), destination)

    assert not destination.exists()
    assert not destination.with_name(f"{destination.name}.part").exists()


def test_download_rejects_an_empty_body(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"")

    destination = tmp_path / "video.mp4"
    with _opened(handler) as client, pytest.raises(ComfyError, match="пустой файл"):
        comfy.download_output(client, OutputFile("video.mp4"), destination)

    assert not destination.exists()


def test_download_rejects_an_http_error(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="gone")

    with _opened(handler) as client, pytest.raises(ComfyError, match="HTTP 404"):
        comfy.download_output(client, OutputFile("video.mp4"), tmp_path / "video.mp4")
