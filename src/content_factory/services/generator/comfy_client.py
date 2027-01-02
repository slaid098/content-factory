"""HTTP transport of one ComfyUI server."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

import httpx

from content_factory.exceptions.generator import ComfyError
from content_factory.schemas.generator.output import OutputFile
from content_factory.schemas.generator.server import ServerConnection

_REQUEST_TIMEOUT = 120.0
_HTTP_ERROR_LIMIT = 500
_CHUNK_SIZE = 1024 * 1024


class _ComfyTransport(Protocol):
    """HTTP operations of ComfyUI used by the generation queue."""

    def submit(
        self,
        workflow: dict[str, Any],
        *,
        extra_data: Mapping[str, Any] | None = None,
    ) -> str:
        """Queue a workflow and return its prompt id."""
        ...

    def history(self, prompt_id: str) -> dict[str, Any] | None:
        """Return the finished history item or ``None`` while running."""
        ...

    def queue(self) -> dict[str, Any]:
        """Return the current ``/queue`` payload."""
        ...

    def history_all(self) -> dict[str, Any]:
        """Return the whole ``/history`` payload."""
        ...

    def system_stats(self) -> dict[str, Any]:
        """Return the server health payload of ``/system_stats``."""
        ...

    def free(self) -> None:
        """Unload models and free memory before the next stage."""
        ...

    def object_info(self, node_class: str | None = None) -> dict[str, Any]:
        """Return one node entry or the whole ``/object_info`` catalog."""
        ...

    def download_to(self, output: OutputFile, destination: Path) -> int:
        """Stream one produced file into *destination* and return its size."""
        ...

    def close(self) -> None:
        """Release the HTTP resources of the client."""
        ...


class ComfyClient:
    """Thin REST client of one ComfyUI server."""

    def __init__(
        self,
        connection: ServerConnection,
        *,
        client: httpx.Client | None = None,
        timeout: float = _REQUEST_TIMEOUT,
    ) -> None:
        """Store the server address; the HTTP client is lazy."""
        self._connection = connection
        self._client = client
        self._owned = client is None
        self._timeout = timeout

    def submit(
        self,
        workflow: dict[str, Any],
        *,
        extra_data: Mapping[str, Any] | None = None,
    ) -> str:
        """Queue a workflow; HTTP 400 carries the rejected graph body.

        Raises:
            ComfyError: ComfyUI rejected the graph or returned no prompt id.
        """
        payload: dict[str, Any] = {"prompt": workflow}
        if extra_data:
            payload["extra_data"] = dict(extra_data)
        response = self._http().post(f"{self._connection.url()}/prompt", json=payload)
        if response.status_code == 400:
            raise ComfyError(f"ComfyUI отверг workflow: {response.text[:_HTTP_ERROR_LIMIT]}")
        _raise_status(response, "постановка workflow")
        prompt_id = _json_body(response, "постановка workflow").get("prompt_id")
        if not prompt_id:
            raise ComfyError(f"ComfyUI не вернул prompt_id: {response.text[:_HTTP_ERROR_LIMIT]}")
        return str(prompt_id)

    def history(self, prompt_id: str) -> dict[str, Any] | None:
        """Return the finished history item, or ``None`` while generating."""
        response = self._http().get(f"{self._connection.url()}/history/{prompt_id}")
        _raise_status(response, "история ComfyUI")
        item = _json_body(response, "история ComfyUI").get(prompt_id)
        return item if isinstance(item, dict) else None

    def queue(self) -> dict[str, Any]:
        """Return the current ``/queue`` payload of the server."""
        response = self._http().get(f"{self._connection.url()}/queue")
        _raise_status(response, "очередь ComfyUI")
        return _json_body(response, "очередь ComfyUI")

    def history_all(self) -> dict[str, Any]:
        """Return the whole ``/history`` payload of the server."""
        response = self._http().get(f"{self._connection.url()}/history")
        _raise_status(response, "история ComfyUI")
        return _json_body(response, "история ComfyUI")

    def system_stats(self) -> dict[str, Any]:
        """Return the health payload of the server without its raw body.

        Returns:
            JSON object of ``/system_stats``.

        Raises:
            ComfyError: The request failed, returned an HTTP error or a non-JSON body.
        """
        try:
            response = self._http().get(f"{self._connection.url()}/system_stats")
        except httpx.HTTPError as ex:
            raise ComfyError(
                f"ComfyUI не ответил на этапе «проверка здоровья»: {type(ex).__name__}"
            ) from ex
        if not response.is_success:
            raise ComfyError(
                f"ComfyUI: ошибка HTTP {response.status_code} на этапе «проверка здоровья»"
            )
        return _json_body(response, "проверка здоровья")

    def free(self) -> None:
        """Unload models and free memory so loader file lists are rescanned.

        Raises:
            ComfyError: The request failed or returned an HTTP error.
        """
        try:
            response = self._http().post(
                f"{self._connection.url()}/free",
                json={"unload_models": True, "free_memory": True},
            )
        except httpx.HTTPError as ex:
            raise ComfyError(
                f"ComfyUI не ответил на этапе «освобождение памяти»: {type(ex).__name__}"
            ) from ex
        _raise_status(response, "освобождение памяти")

    def object_info(self, node_class: str | None = None) -> dict[str, Any]:
        """Return the ``/object_info`` entry of one node class.

        Args:
            node_class: ComfyUI node class name; ``None`` asks for the whole
                catalog.

        Returns:
            Node description, or an empty mapping for an unknown class.

        Raises:
            ComfyError: The request failed or returned an HTTP error.
        """
        suffix = "" if node_class is None else f"/{node_class}"
        try:
            response = self._http().get(f"{self._connection.url()}/object_info{suffix}")
        except httpx.HTTPError as ex:
            raise ComfyError(
                f"ComfyUI не ответил на этапе «описание узла»: {type(ex).__name__}"
            ) from ex
        _raise_status(response, "описание узла")
        payload = _json_body(response, "описание узла")
        if node_class is None:
            return payload
        entry = payload.get(node_class)
        return entry if isinstance(entry, dict) else {}

    def download_to(self, output: OutputFile, destination: Path) -> int:
        """Stream one produced file into *destination* and verify completeness.

        The body goes to ``<destination>.part`` first and replaces the target
        only after the whole answer arrived, so an interrupted download never
        leaves a usable-looking half file. A declared ``Content-Length`` that
        does not match the received size and an empty body are errors.

        Args:
            output: File reference taken from the ComfyUI history.
            destination: Target path; its parent directory must exist.

        Returns:
            Number of bytes written.

        Raises:
            ComfyError: The request failed, the body was short or empty.
        """
        part = destination.with_name(f"{destination.name}.part")
        expected: int | None = None
        size = 0
        try:
            with self._http().stream(
                "GET",
                f"{self._connection.url()}/view",
                params={
                    "filename": output.filename,
                    "subfolder": output.subfolder,
                    "type": output.folder_type,
                },
            ) as response:
                if not response.is_success:
                    response.read()
                    _raise_status(response, "скачивание результата")
                expected = _content_length(response)
                with part.open("wb") as file:
                    for chunk in response.iter_bytes(chunk_size=_CHUNK_SIZE):
                        file.write(chunk)
                        size += len(chunk)
            if expected is not None and size != expected:
                raise ComfyError(f"скачивание результата: получено {size} из {expected} байт")
            if size == 0:
                raise ComfyError("скачивание результата: ComfyUI вернул пустой файл")
            part.replace(destination)
        except httpx.HTTPError as ex:
            raise ComfyError(
                f"ComfyUI не ответил на этапе «скачивание результата»: {type(ex).__name__}"
            ) from ex
        finally:
            part.unlink(missing_ok=True)
        return size

    def close(self) -> None:
        """Close the HTTP client when this instance owns it."""
        if self._owned and self._client is not None and not self._client.is_closed:
            self._client.close()
        if self._owned:
            self._client = None

    def _http(self) -> httpx.Client:
        """Return the lazy HTTP client."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.Client(timeout=httpx.Timeout(self._timeout, connect=60.0))
        return self._client


def _raise_status(response: httpx.Response, stage: str) -> None:
    """Convert an unsuccessful HTTP response into :class:`ComfyError`."""
    if response.is_success:
        return
    raise ComfyError(
        f"ComfyUI: ошибка HTTP {response.status_code} на этапе «{stage}»: "
        f"{response.text[:_HTTP_ERROR_LIMIT]}"
    )


def _content_length(response: httpx.Response) -> int | None:
    """Return the declared body size or ``None`` when the answer is chunked."""
    raw = response.headers.get("content-length")
    if raw is None:
        return None
    try:
        length = int(raw)
    except ValueError:
        return None
    return length if length >= 0 else None


def _json_body(response: httpx.Response, stage: str) -> dict[str, Any]:
    """Parse a ComfyUI JSON object or raise :class:`ComfyError`."""
    try:
        payload: Any = response.json()
    except ValueError as ex:
        raise ComfyError(f"ComfyUI вернул не JSON на этапе «{stage}»") from ex
    if not isinstance(payload, dict):
        raise ComfyError(f"ComfyUI вернул не объект на этапе «{stage}»")
    return payload


__all__ = ["ComfyClient", "OutputFile", "_ComfyTransport"]
