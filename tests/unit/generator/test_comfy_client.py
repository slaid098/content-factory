"""ComfyUI HTTP client: endpoints, error mapping and HTTP ownership."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from content_factory.exceptions.generator import ComfyError
from content_factory.schemas.generator.server import ServerConnection
from content_factory.services.generator.comfy_client import ComfyClient, _OutputFile

_CONNECTION = ServerConnection(
    contract_id="contract-1",
    ip="10.0.0.1",
    port=8188,
    gpu="RTX 4090",
    image="comfy:latest",
)


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> ComfyClient:
    """Build a client over an in-memory HTTP transport."""
    return ComfyClient(_CONNECTION, client=httpx.Client(transport=httpx.MockTransport(handler)))


def _json(payload: object, status: int = 200) -> httpx.Response:
    """Return a JSON response with the given status."""
    return httpx.Response(status, json=payload)


def test_submit_posts_workflow_with_extra_data_and_returns_prompt_id() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), dict(json.loads(request.content))))
        return _json({"prompt_id": "prompt-1"})

    client = _client(handler)
    try:
        prompt_id = client.submit({"1": {"class_type": "LoadImage"}}, extra_data={"client_id": "x"})
    finally:
        client.close()

    assert prompt_id == "prompt-1"
    assert seen == [
        (
            "http://10.0.0.1:8188/prompt",
            {"prompt": {"1": {"class_type": "LoadImage"}}, "extra_data": {"client_id": "x"}},
        )
    ]


def test_submit_omits_empty_extra_data() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "extra_data" not in json.loads(request.content)
        return _json({"prompt_id": 42})

    client = _client(handler)
    try:
        assert client.submit({"1": {}}) == "42"
    finally:
        client.close()


def test_submit_reports_rejected_graph_with_body() -> None:
    client = _client(lambda _: httpx.Response(400, text="bad graph"))
    try:
        with pytest.raises(ComfyError, match="отверг workflow: bad graph"):
            client.submit({"1": {}})
    finally:
        client.close()


def test_submit_raises_on_http_error() -> None:
    client = _client(lambda _: httpx.Response(500, text="boom"))
    try:
        with pytest.raises(ComfyError, match="ошибка HTTP 500.*постановка workflow"):
            client.submit({"1": {}})
    finally:
        client.close()


def test_submit_requires_prompt_id() -> None:
    client = _client(lambda _: _json({"number": 1}))
    try:
        with pytest.raises(ComfyError, match="не вернул prompt_id"):
            client.submit({"1": {}})
    finally:
        client.close()


def test_history_returns_finished_item_only() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://10.0.0.1:8188/history/prompt-1"
        return _json({"prompt-1": {"status": {}}, "other": {"status": {}}})

    client = _client(handler)
    try:
        assert client.history("prompt-1") == {"status": {}}
    finally:
        client.close()


def test_history_returns_none_for_unknown_or_non_dict_item() -> None:
    client = _client(lambda _: _json({"prompt-1": ["not", "a", "dict"]}))
    try:
        assert client.history("prompt-1") is None
        assert client.history("missing") is None
    finally:
        client.close()


def test_history_raises_on_http_error() -> None:
    client = _client(lambda _: httpx.Response(503, text="down"))
    try:
        with pytest.raises(ComfyError, match="история ComfyUI"):
            client.history("prompt-1")
    finally:
        client.close()


def test_queue_and_history_all_return_payloads() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/queue":
            return _json({"queue_running": [], "queue_pending": []})
        assert request.url.path == "/history"
        return _json({"prompt-1": {"status": {}}})

    client = _client(handler)
    try:
        assert client.queue() == {"queue_running": [], "queue_pending": []}
        assert client.history_all() == {"prompt-1": {"status": {}}}
    finally:
        client.close()


def test_queue_raises_on_http_error() -> None:
    client = _client(lambda _: httpx.Response(500, text="boom"))
    try:
        with pytest.raises(ComfyError, match="очередь ComfyUI"):
            client.queue()
    finally:
        client.close()


def test_system_stats_returns_health_payload() -> None:
    client = _client(lambda _: _json({"system": {"os": "posix"}}))
    try:
        assert client.system_stats() == {"system": {"os": "posix"}}
    finally:
        client.close()


def test_system_stats_maps_transport_http_and_body_errors() -> None:
    def failing(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    client = _client(failing)
    try:
        with pytest.raises(ComfyError, match="проверка здоровья.*ConnectError"):
            client.system_stats()
    finally:
        client.close()

    client = _client(lambda _: httpx.Response(500, text="boom"))
    try:
        with pytest.raises(ComfyError, match="HTTP 500.*проверка здоровья"):
            client.system_stats()
    finally:
        client.close()

    client = _client(lambda _: httpx.Response(200, text="not json"))
    try:
        with pytest.raises(ComfyError, match="не JSON.*проверка здоровья"):
            client.system_stats()
    finally:
        client.close()

    client = _client(lambda _: _json(["list"]))
    try:
        with pytest.raises(ComfyError, match="не объект.*проверка здоровья"):
            client.system_stats()
    finally:
        client.close()


def test_free_unloads_models() -> None:
    seen: list[tuple[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200)

    client = _client(handler)
    try:
        client.free()
    finally:
        client.close()

    assert seen == [("/free", {"unload_models": True, "free_memory": True})]


def test_free_maps_transport_and_http_errors() -> None:
    def failing(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    client = _client(failing)
    try:
        with pytest.raises(ComfyError, match="освобождение памяти.*ReadTimeout"):
            client.free()
    finally:
        client.close()

    client = _client(lambda _: httpx.Response(409, text="busy"))
    try:
        with pytest.raises(ComfyError, match="HTTP 409.*освобождение памяти"):
            client.free()
    finally:
        client.close()


def test_object_info_returns_catalog_or_one_entry() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/object_info":
            return _json({"KSampler": {"input": {}}})
        assert request.url.path == "/object_info/KSampler"
        return _json({"KSampler": {"input": {}}})

    client = _client(handler)
    try:
        assert client.object_info() == {"KSampler": {"input": {}}}
        assert client.object_info("KSampler") == {"input": {}}
    finally:
        client.close()


def test_object_info_returns_empty_mapping_for_unknown_or_non_dict_entry() -> None:
    client = _client(lambda _: _json({"Known": ["not", "a", "mapping"]}))
    try:
        assert client.object_info("Missing") == {}
        assert client.object_info("Known") == {}
    finally:
        client.close()


def test_object_info_maps_transport_and_http_errors() -> None:
    def failing(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    client = _client(failing)
    try:
        with pytest.raises(ComfyError, match="описание узла.*ConnectError"):
            client.object_info("KSampler")
    finally:
        client.close()

    client = _client(lambda _: httpx.Response(500, text="boom"))
    try:
        with pytest.raises(ComfyError, match="HTTP 500.*описание узла"):
            client.object_info()
    finally:
        client.close()


def test_download_requests_output_file() -> None:
    seen: list[httpx.QueryParams] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/view"
        seen.append(request.url.params)
        return httpx.Response(200, content=b"mp4-bytes")

    client = _client(handler)
    try:
        payload = client.download(_OutputFile(filename="clip.mp4", subfolder="sub"))
    finally:
        client.close()

    assert payload == b"mp4-bytes"
    assert seen[0] == httpx.QueryParams(
        {"filename": "clip.mp4", "subfolder": "sub", "type": "output"}
    )


def test_download_raises_on_http_error() -> None:
    client = _client(lambda _: httpx.Response(404, text="gone"))
    try:
        with pytest.raises(ComfyError, match="HTTP 404.*скачивание результата"):
            client.download(_OutputFile(filename="clip.mp4"))
    finally:
        client.close()


def test_borrowed_client_is_not_closed_by_owner() -> None:
    borrowed = httpx.Client(transport=httpx.MockTransport(lambda _: _json({})))
    client = ComfyClient(_CONNECTION, client=borrowed)
    client.close()
    try:
        assert borrowed.is_closed is False
        assert client._client is borrowed
    finally:
        borrowed.close()


def test_owned_client_is_lazy_and_closed_once() -> None:
    client = ComfyClient(_CONNECTION)
    http = client._http()
    assert http.is_closed is False
    assert client._http() is http

    client.close()
    assert http.is_closed is True
    assert client._client is None
    client.close()
