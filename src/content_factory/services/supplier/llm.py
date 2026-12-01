"""OpenAI-compatible chat client returning parsed JSON.

The supplier uses one client for query generation and, later, for the video
classifier. Transport failures, timeouts, HTTP 429 and HTTP 5xx are retried
three times; other HTTP errors fail immediately. The prompt, the images, the
API key and the response body never reach the logs.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

import httpx
from pydantic import SecretStr
from tenacity import Retrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from content_factory.exceptions.supplier import LlmError

_ATTEMPTS = 3
_PRINTABLE_KEY_RANGE = range(33, 127)


class _EndpointSettings(Protocol):
    """The endpoint fields ``chat_json`` needs from a settings object."""

    api_key: SecretStr | None
    api_url: str
    timeout_seconds: float


class _TransientLlmError(LlmError):
    """Internal signal: the endpoint may answer the next attempt."""


def chat_json(
    settings: _EndpointSettings,
    messages: Sequence[Mapping[str, Any]],
    *,
    model: str | None = None,
    temperature: float = 0.0,
    images: Sequence[bytes] = (),
) -> Any:
    """Send one chat-completions request and return its decoded JSON content.

    Args:
        settings: Object with ``api_key``, ``api_url`` and ``timeout_seconds``.
        messages: Chat messages in the OpenAI-compatible format.
        model: Model name; the settings model is used when omitted.
        temperature: Sampling temperature passed to the API.
        images: JPEG images appended to the last user message.

    Returns:
        The value parsed from the assistant message content.

    Raises:
        LlmError: The endpoint failed after every attempt, rejected the
            request or returned an unusable JSON content.
    """
    payload = {
        "model": _model_name(settings, model),
        "messages": _messages(messages, images),
        "temperature": temperature,
        "stream": False,
    }
    headers = {"Content-Type": "application/json"}
    authorization = _authorization(settings)
    if authorization is not None:
        headers["Authorization"] = authorization
    url = f"{settings.api_url.rstrip('/')}/chat/completions"

    for attempt in _retrying():
        with attempt:
            return _request(url, payload, headers, settings.timeout_seconds)
    raise LlmError("не удалось получить ответ LLM")  # pragma: no cover


def _retrying() -> Retrying:
    """Build the retry policy of one chat request."""
    return Retrying(
        stop=stop_after_attempt(_ATTEMPTS),
        wait=wait_exponential(multiplier=0.5, min=0.5, max=4),
        retry=retry_if_exception_type(_TransientLlmError),
        reraise=True,
        sleep=_sleep,
    )


def _sleep(seconds: float) -> None:
    """Pause between retries; tests replace it to stay fast."""
    time.sleep(seconds)


def _request(
    url: str,
    payload: Mapping[str, Any],
    headers: Mapping[str, str],
    timeout_seconds: float,
) -> Any:
    """Send one request, classify its status and parse the JSON content."""
    try:
        with httpx.Client(timeout=timeout_seconds) as http:
            response = http.post(url, json=payload, headers=headers)
    except httpx.LocalProtocolError:
        raise LlmError("не удалось отправить запрос к LLM") from None
    except (httpx.TransportError, httpx.TimeoutException) as ex:
        raise _TransientLlmError("LLM недоступен или не ответил вовремя") from ex
    except httpx.InvalidURL as ex:
        raise LlmError("неверный адрес LLM") from ex
    _check_status(response)
    return _parse_response(response)


def _check_status(response: httpx.Response) -> None:
    """Raise a retryable or permanent error for an unsuccessful response."""
    if response.is_success:
        return
    status = response.status_code
    if status == 429 or status >= 500:
        raise _TransientLlmError(f"LLM временно недоступен (код {status})")
    raise LlmError(f"LLM вернул ошибку (код {status})")


def _parse_response(response: httpx.Response) -> Any:
    """Extract the assistant content and decode its JSON value."""
    try:
        payload = response.json()
    except ValueError as ex:
        raise LlmError("LLM вернул не JSON") from ex
    content = _strip_fence(_message_content(payload))
    try:
        return json.loads(content)
    except json.JSONDecodeError as ex:
        raise LlmError("LLM вернул битый JSON") from ex


def _message_content(payload: object) -> str:
    """Extract the non-empty message content from a chat-completions body."""
    if not isinstance(payload, dict):
        raise LlmError("LLM вернул не объект")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LlmError("LLM не вернул choices")
    first = choices[0]
    if not isinstance(first, dict):
        raise LlmError("LLM вернул неверный choice")
    message = first.get("message")
    if not isinstance(message, dict):
        raise LlmError("LLM не вернул сообщение")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise LlmError("LLM вернул пустой ответ")
    return content


def _strip_fence(content: str) -> str:
    """Remove an optional ```json markdown fence around the content."""
    text = content.strip()
    if not text.startswith("```") or not text.endswith("```"):
        return text
    newline = text.find("\n")
    if newline == -1:
        return text
    return text[newline + 1 : -3].strip()


def _messages(
    messages: Sequence[Mapping[str, Any]],
    images: Sequence[bytes],
) -> list[dict[str, Any]]:
    """Copy the chat messages and append images to the last user message."""
    prepared = [dict(message) for message in messages]
    if not images:
        return prepared
    for message in reversed(prepared):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            parts: list[Any] = [{"type": "text", "text": content}]
        elif isinstance(content, list):
            parts = list(content)
        else:
            parts = []
        parts.extend(_image_part(image) for image in images)
        message["content"] = parts
        return prepared
    raise LlmError("нет сообщения пользователя для изображений")


def _image_part(image: bytes) -> dict[str, Any]:
    """Encode one JPEG image as an OpenAI-compatible image part."""
    encoded = base64.b64encode(image).decode("ascii")
    return {
        "type": "image_url",
        "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
    }


def _authorization(settings: _EndpointSettings) -> str | None:
    """Build the bearer header without ever exposing a malformed key."""
    if settings.api_key is None:
        return None
    key = settings.api_key.get_secret_value()
    if any(ord(char) not in _PRINTABLE_KEY_RANGE for char in key):
        raise LlmError("ключ LLM содержит недопустимые символы")
    return f"Bearer {key}"


def _model_name(settings: _EndpointSettings, model: str | None) -> str:
    """Return the explicit model or the model field of the settings."""
    if model is not None and model.strip():
        return model.strip()
    value = getattr(settings, "model", None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise LlmError("не задана модель LLM")


__all__ = ["chat_json"]
