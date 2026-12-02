"""The supplier LLM client against a mocked HTTP transport."""

from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from content_factory.config.settings import QueryGeneratorSettings
from content_factory.exceptions.supplier import LlmError, LlmResponseError
from content_factory.services.supplier import llm
from content_factory.services.supplier.llm import chat_json

_KIND = "json"


def _settings(*, key: str | None = "secret-key") -> QueryGeneratorSettings:
    return QueryGeneratorSettings(
        OPENAI_API_KEY=SecretStr(key) if key is not None else None,
        OPENAI_BASE_URL="https://llm.test/v1",
        timeout_seconds=5,
    )


def _use_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    """Route every client the module opens through a mock transport."""

    def factory(**kwargs: Any) -> httpx.Client:
        kwargs.setdefault("transport", httpx.MockTransport(handler))
        return httpx.Client(**kwargs)

    fake = SimpleNamespace(
        Client=factory,
        InvalidURL=httpx.InvalidURL,
        LocalProtocolError=httpx.LocalProtocolError,
        TimeoutException=httpx.TimeoutException,
        TransportError=httpx.TransportError,
    )
    monkeypatch.setattr(llm, "httpx", fake)
    monkeypatch.setattr(llm, "_sleep", lambda _seconds: None)


def _content_response(content: str, status: int = 200) -> httpx.Response:
    body = {"choices": [{"message": {"content": content}}]}
    return httpx.Response(status, json=body)


def test_chat_json_posts_messages_and_parses_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _content_response(json.dumps({"ok": True}))

    _use_transport(monkeypatch, handler)

    result = chat_json(_settings(), [{"role": "user", "content": "привет"}])

    assert result == {"ok": True}
    assert len(seen) == 1
    request = seen[0]
    assert str(request.url) == "https://llm.test/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer secret-key"
    body = json.loads(request.content)
    assert body["model"] == "deepseek-v4.1-flash"
    assert body["temperature"] == 0.0
    assert body["messages"] == [{"role": "user", "content": "привет"}]


def test_chat_json_accepts_explicit_model_and_temperature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return _content_response("[]")

    _use_transport(monkeypatch, handler)

    chat_json(
        _settings(),
        [{"role": "user", "content": "x"}],
        model="other-model",
        temperature=0.9,
    )

    assert payloads[0]["model"] == "other-model"
    assert payloads[0]["temperature"] == 0.9


def test_chat_json_passes_reasoning_effort_and_max_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return _content_response("[]")

    _use_transport(monkeypatch, handler)

    chat_json(
        _settings(),
        [{"role": "user", "content": "x"}],
        reasoning_effort="max",
        max_tokens=4000,
    )

    assert payloads[0]["reasoning_effort"] == "max"
    assert payloads[0]["max_tokens"] == 4000


def test_chat_json_omits_optional_fields_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return _content_response("[]")

    _use_transport(monkeypatch, handler)

    chat_json(_settings(), [{"role": "user", "content": "x"}])

    assert "reasoning_effort" not in payloads[0]
    assert "max_tokens" not in payloads[0]


def test_chat_json_strips_a_json_fence(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_transport(
        monkeypatch,
        lambda request: _content_response("```json\n[1, 2]\n```"),
    )

    assert chat_json(_settings(), [{"role": "user", "content": "x"}]) == [1, 2]


def test_chat_json_no_longer_accepts_images() -> None:
    with pytest.raises(TypeError):
        chat_json(  # type: ignore[call-arg]
            _settings(),
            [{"role": "user", "content": "x"}],
            images=[b"jpeg"],
        )


def test_chat_json_retries_transient_status(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503)
        return _content_response("true")

    _use_transport(monkeypatch, handler)

    assert chat_json(_settings(), [{"role": "user", "content": "x"}]) is True
    assert len(calls) == 2


def test_chat_json_retries_transport_errors_then_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("offline", request=request)

    _use_transport(monkeypatch, handler)

    with pytest.raises(LlmError, match="временно недоступ"):
        chat_json(_settings(), [{"role": "user", "content": "x"}])
    assert len(calls) == 3


def test_chat_json_fails_fast_on_client_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(400)

    _use_transport(monkeypatch, handler)

    with pytest.raises(LlmError, match="код 400"):
        chat_json(_settings(), [{"role": "user", "content": "x"}])
    assert len(calls) == 1


@pytest.mark.parametrize(
    "content",
    ["not json", "", '{"partial":'],
)
def test_chat_json_rejects_unusable_content(
    monkeypatch: pytest.MonkeyPatch,
    content: str,
) -> None:
    _use_transport(monkeypatch, lambda request: _content_response(content))

    with pytest.raises(LlmResponseError):
        chat_json(_settings(), [{"role": "user", "content": "x"}])


def test_chat_json_never_logs_key_prompt_or_body(
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[dict[str, Any]],
) -> None:
    _use_transport(
        monkeypatch,
        lambda request: _content_response('{"answer": "response-secret"}'),
    )

    chat_json(_settings(), [{"role": "user", "content": "prompt-secret"}])

    messages = " ".join(str(record["message"]) for record in log_records)
    assert "secret-key" not in messages
    assert "prompt-secret" not in messages
    assert "response-secret" not in messages
