"""HTTP client of the Clef decision model shared by the project checks.

Clef answers ``noul`` scores between 0 and 1 for the questions of one image.
The API key, the image and the response body never reach the logs or an
exception message; the caller supplies the error type of its own capsule.
"""

from __future__ import annotations

import base64
import math
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

import httpx
from loguru import logger
from pydantic import SecretStr

from content_factory.exceptions.errors import ContentFactoryError

_ATTEMPTS = 2
_PAUSE = 1.0
_REQUEST_TIMEOUT = 30.0
# 408, 425 and 429 mean "try later", not a rejected key or payload: one pause
# and one repeat are cheaper than failing the video while the server is busy.
_RETRY_STATUSES = frozenset({408, 425, 429})
_PRINTABLE_KEY_RANGE = range(33, 127)


class _ClefSettings(Protocol):
    """Endpoint fields the Clef client needs from a settings object."""

    api_url: str
    api_key: SecretStr | None
    clef_model: str


class _ClefTransport(Protocol):
    """One question set of Clef used by a safety or supplier check."""

    def scores(self, png: bytes) -> dict[str, float]:
        """Return the ``noul`` score of every question for one frame."""
        ...


class ClefClient:
    """HTTP client of the Clef decision model with a caller-owned question set."""

    def __init__(
        self,
        settings: _ClefSettings,
        *,
        questions: Mapping[str, str],
        state: str,
        error_cls: type[ContentFactoryError],
        client: httpx.Client | None = None,
        timeout: float = _REQUEST_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        model: str | None = None,
        attempts: int = _ATTEMPTS,
    ) -> None:
        """Store the endpoint and the questions; the HTTP client is lazy.

        Args:
            settings: Object with ``api_url``, ``api_key`` and ``clef_model``.
            questions: Question name and instructions sent with every frame.
            state: Shared state line of the request.
            error_cls: Capsule error raised when Clef cannot be trusted.
            client: Injected HTTP client, used by the tests.
            timeout: Request timeout in seconds.
            sleep: Pause between the attempts; tests replace it.
            model: Model override of one profile check.
            attempts: Number of HTTP attempts; the default keeps two.
        """
        self._url = f"{settings.api_url.rstrip('/')}/systemone"
        self._model = model if model is not None else settings.clef_model
        self._key = settings.api_key
        self._questions = tuple(questions.items())
        self._state = state
        self._error = error_cls
        self._client = client
        self._timeout = timeout
        self._sleep = sleep
        self._attempts = max(1, attempts)

    def scores(self, png: bytes) -> dict[str, float]:
        """Ask Clef about one frame and return every ``noul`` score.

        A network error, ``408``, ``425``, ``429`` or a 5xx answer is retried
        once; an unusable body, a missing answer or a score outside ``0..1``
        fails at once.

        Args:
            png: Encoded frame image.

        Returns:
            Scores keyed by the question names.

        Raises:
            ContentFactoryError: The concrete ``error_cls`` of the caller:
                Clef is unreachable, rejected the request or returned an
                answer that cannot be trusted. Secrets, the image and the
                response body are never included in the message.
        """
        payload = self._payload(png)
        headers = self._headers()
        last = "нет ответа"
        for attempt in range(1, self._attempts + 1):
            try:
                response = self._post(payload, headers)
            except httpx.InvalidURL as ex:
                raise self._error("неверный адрес Clef") from ex
            except httpx.RequestError as ex:
                last = "Clef недоступен или не ответил вовремя"
                logger.bind(attempt=attempt, error_type=type(ex).__name__).warning(
                    "Clef не ответил — повтор"
                )
            else:
                if response.is_success:
                    return self._scores(response)
                if response.status_code < 500 and response.status_code not in _RETRY_STATUSES:
                    raise self._error(f"Clef вернул ошибку (код {response.status_code})")
                last = f"Clef вернул ошибку (код {response.status_code})"
                logger.bind(attempt=attempt, status=response.status_code).warning(
                    "Clef ответил ошибкой — повтор"
                )
            if attempt < self._attempts:
                self._sleep(_PAUSE)
        raise self._error(f"Clef не ответил за {self._attempts} попытки: {last}")

    def _payload(self, png: bytes) -> dict[str, Any]:
        """Build the System One request with one image and the questions."""
        return {
            "model": self._model,
            "state": self._state,
            "images": [base64.b64encode(png).decode("ascii")],
            "questions": {
                key: {"type": "noul", "instructions": instructions}
                for key, instructions in self._questions
            },
        }

    def _headers(self) -> dict[str, str]:
        """Build the JSON and optional Bearer headers without exposing the key."""
        headers = {"Content-Type": "application/json"}
        authorization = _bearer_header(self._key, self._error)
        if authorization is not None:
            headers["Authorization"] = authorization
        return headers

    def _post(self, payload: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
        """Send one request, reusing an injected client when the tests pass one."""
        if self._client is None:
            with httpx.Client(timeout=self._timeout) as http:
                return http.post(self._url, json=payload, headers=headers)
        return self._client.post(self._url, json=payload, headers=headers, timeout=self._timeout)

    def _scores(self, response: httpx.Response) -> dict[str, float]:
        """Parse and validate every ``answers[key].noul`` of one response."""
        try:
            payload: Any = response.json()
        except ValueError as ex:
            raise self._error("Clef вернул не JSON") from ex
        if not isinstance(payload, Mapping):
            raise self._error("Clef вернул не объект")
        answers = payload.get("answers")
        if not isinstance(answers, Mapping):
            raise self._error("Clef не вернул answers")
        scores: dict[str, float] = {}
        for name, _ in self._questions:
            answer = answers.get(name)
            value = answer.get("noul") if isinstance(answer, Mapping) else None
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise self._error(f"Clef не вернул число для вопроса {name}")
            number = float(value)
            if not math.isfinite(number) or not 0.0 <= number <= 1.0:
                raise self._error(f"Clef вернул вне 0..1 для вопроса {name}: {number}")
            scores[name] = number
        return scores


def _bearer_header(key: SecretStr | None, error: type[ContentFactoryError]) -> str | None:
    """Build the Bearer header without ever exposing a malformed key."""
    if key is None:
        return None
    value = key.get_secret_value()
    if any(ord(char) not in _PRINTABLE_KEY_RANGE for char in value):
        raise error("ключ Clef содержит недопустимые символы")
    return f"Bearer {value}"


__all__ = ["ClefClient"]
