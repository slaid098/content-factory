"""Shared validation helpers of the generator cube family."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.generator.server import ServerConnection

_OWN_LABEL = "content-factory-generator"
_RETRYABLE_STATUSES = frozenset({408, 425, 429})
_PREFIX_STATUS_RE = re.compile(
    r"^\s*(?:comfyui\s*:\s*)?(?:ошибка\s+)?http\s+(\d{3})\b", re.IGNORECASE
)
_SERVER_KEYS = ("server", "server_ref")
_SERVER_REF_KEYS = (
    "contract_id",
    "ip",
    "port",
    "gpu",
    "image",
    "server_id",
    "journal_id",
    "row_id",
    "label",
    "ssh_host",
    "ssh_port",
    "ssh_user",
    "ssh_key",
    "ssh_host_key",
    "retain",
)
_MAX_SEGMENT_BYTES = 255


class _ArtifactError(ValueError):
    """A file reference or destination path violates the safety contract."""


@dataclass(frozen=True, slots=True)
class _ServerRef:
    """Parsed reference to one rented ComfyUI server.

    ``ssh_host``/``ssh_port``/``ssh_user``/``ssh_key`` carry the key-only SSH
    access used by the encode-to-sample file transition. ``ssh_host_key``
    pins the public host key supplied by the provider, when it is known.
    """

    contract_id: str
    ip: str = ""
    port: int | None = None
    gpu: str = ""
    image: str = ""
    server_id: str | None = None
    label: str | None = None
    ssh_host: str = ""
    ssh_port: int | None = None
    ssh_user: str = "root"
    ssh_key: str = ""
    ssh_host_key: str = ""
    retain: bool = False

    def connection(self) -> ServerConnection:
        """Return the complete server connection or raise a reference error."""
        if not self.ip or self.port is None:
            raise _ArtifactError("в ссылке на сервер нет ip или port")
        return ServerConnection(
            contract_id=self.contract_id,
            ip=self.ip,
            port=self.port,
            gpu=self.gpu,
            image=self.image,
            ssh_host=self.ssh_host,
            ssh_port=self.ssh_port,
            ssh_user=self.ssh_user,
            ssh_key=self.ssh_key,
            ssh_host_key=self.ssh_host_key,
        )

    def link(self, *, full: bool = True) -> dict[str, Any]:
        """Return the serializable server reference shared with the result."""
        result: dict[str, Any] = {
            "contract_id": self.contract_id,
            "ip": self.ip,
            "port": self.port,
        }
        if full:
            result["gpu"] = self.gpu
            result["image"] = self.image
        if self.ssh_host:
            result["ssh_host"] = self.ssh_host
        if self.ssh_port is not None:
            result["ssh_port"] = self.ssh_port
        if (self.ssh_host or self.ssh_key) and self.ssh_user:
            result["ssh_user"] = self.ssh_user
        if self.ssh_key:
            result["ssh_key"] = self.ssh_key
        if self.ssh_host_key:
            result["ssh_host_key"] = self.ssh_host_key
        if self.retain:
            result["retain"] = True
        return result


@dataclass(frozen=True, slots=True)
class _Artifact:
    """Validated reference to one ComfyUI output file."""

    filename: str
    subfolder: str
    type: str

    def as_dict(self) -> dict[str, str]:
        """Return the public output reference mapping."""
        return {
            "filename": self.filename,
            "subfolder": self.subfolder,
            "type": self.type,
        }


def _require_text(value: object, label: str) -> str:
    """Return a non-empty string value or raise an artifact error."""
    if not isinstance(value, str) or not value.strip():
        raise _ArtifactError(f"{label} должен быть непустой строкой")
    if "\x00" in value:
        raise _ArtifactError(f"{label} содержит NUL")
    return value


def _parse_port(raw: object, label: str = "port сервера") -> int | None:
    """Parse an optional TCP port, rejecting booleans and invalid numbers."""
    if raw is None:
        return None
    if isinstance(raw, str) and raw.strip().isdigit():
        raw = int(raw.strip())
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise _ArtifactError(f"{label} должен быть целым")
    if not 1 <= raw <= 65535:
        raise _ArtifactError(f"{label} вне диапазона 1..65535")
    return raw


def _parse_text_field(raw: object, label: str) -> str:
    """Parse an optional text field of a server reference into a string."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise _ArtifactError(f"{label} должен быть строкой")
    if "\x00" in raw:
        raise _ArtifactError(f"{label} содержит NUL")
    return raw.strip()


def _parse_retain(raw: object) -> bool:
    """Parse the opt-in lease retention flag of a server reference."""
    if raw is None:
        return False
    if not isinstance(raw, bool):
        raise _ArtifactError("retain сервера должен быть булевым")
    return raw


def _parse_server_mapping(raw: Mapping[str, Any]) -> _ServerRef | None:
    """Parse a mapping with an optional server reference."""
    if "contract_id" not in raw:
        return None
    contract_id = raw.get("contract_id")
    if not isinstance(contract_id, str) or not contract_id.strip():
        raise _ArtifactError("contract_id сервера должен быть непустой строкой")
    ip = raw.get("ip", "")
    if ip is None:
        ip = ""
    if not isinstance(ip, str):
        raise _ArtifactError("ip сервера должен быть строкой")
    gpu = raw.get("gpu", "")
    if gpu is None:
        gpu = ""
    if not isinstance(gpu, str):
        raise _ArtifactError("gpu сервера должен быть строкой")
    image = raw.get("image", "")
    if image is None:
        image = ""
    if not isinstance(image, str):
        raise _ArtifactError("image сервера должен быть строкой")
    label = raw.get("label")
    if label is not None and not isinstance(label, str):
        raise _ArtifactError("label сервера должен быть строкой")
    server_id = _server_id_of(raw)
    return _ServerRef(
        contract_id=contract_id.strip(),
        ip=ip.strip(),
        port=_parse_port(raw.get("port")),
        gpu=gpu,
        image=image,
        server_id=server_id,
        label=label,
        ssh_host=_parse_text_field(raw.get("ssh_host"), "ssh_host сервера"),
        ssh_port=_parse_port(raw.get("ssh_port"), "ssh_port сервера"),
        ssh_user=_parse_text_field(raw.get("ssh_user"), "ssh_user сервера") or "root",
        ssh_key=_parse_text_field(raw.get("ssh_key"), "ssh_key сервера"),
        ssh_host_key=_parse_text_field(raw.get("ssh_host_key"), "ssh_host_key сервера"),
        retain=_parse_retain(raw.get("retain")),
    )


def _server_id_of(raw: Mapping[str, Any]) -> str | None:
    """Read an optional journal identifier of a server reference."""
    for key in ("server_id", "journal_id", "row_id"):
        value = raw.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise _ArtifactError(f"{key} сервера должен быть непустой строкой")
        return value.strip()
    return None


def parse_server_ref(raw: object) -> _ServerRef | None:
    """Parse *raw* into a server reference or return ``None`` when absent."""
    if raw is None:
        return None
    if isinstance(raw, str):
        contract_id = _require_text(raw, "contract_id сервера").strip()
        return _ServerRef(contract_id=contract_id)
    if isinstance(raw, Mapping):
        parsed = _parse_server_mapping(raw)
        if parsed is not None:
            return parsed
        nested = raw.get("server") if "server" in raw else raw.get("server_ref")
        if nested is not None and nested is not raw:
            return parse_server_ref(nested)
        if "contract_id" in raw:
            raise _ArtifactError("contract_id сервера должен быть непустой строкой")
        raise _ArtifactError("в ссылке на сервер нет contract_id")
    connection = getattr(raw, "connection", None)
    if connection is not None and connection is not raw:
        return parse_server_ref(connection)
    obj_contract = getattr(raw, "contract_id", None)
    if obj_contract is None:
        raise _ArtifactError("ссылка на сервер должна быть словарём, строкой или ServerConnection")
    fields: dict[str, Any] = {"contract_id": obj_contract}
    for key in (
        "ip",
        "port",
        "gpu",
        "image",
        "label",
        "server_id",
        "ssh_host",
        "ssh_port",
        "ssh_user",
        "ssh_key",
        "ssh_host_key",
        "retain",
    ):
        value = getattr(raw, key, None)
        if value is not None:
            fields[key] = value
    return parse_server_ref(fields)


def extract_server_ref(inputs: Mapping[str, Any]) -> _ServerRef | None:
    """Extract the server reference from item inputs or persisted state."""
    for key in _SERVER_KEYS:
        if key in inputs and inputs[key] is not None:
            return parse_server_ref(inputs[key])
    if "contract_id" in inputs:
        return parse_server_ref({key: inputs[key] for key in _SERVER_REF_KEYS if key in inputs})
    state = inputs.get("state")
    if isinstance(state, Mapping):
        for key in _SERVER_KEYS:
            if key in state and state[key] is not None:
                return parse_server_ref(state[key])
        if "contract_id" in state:
            return parse_server_ref({key: state[key] for key in _SERVER_REF_KEYS if key in state})
    return None


def _validate_relative_path(raw: object, label: str, *, allow_empty: bool = False) -> str:
    """Validate one relative POSIX path inside a work directory."""
    if not isinstance(raw, str):
        raise _ArtifactError(f"{label} должен быть строкой")
    if allow_empty and raw == "":
        return raw
    if not raw.strip():
        raise _ArtifactError(f"{label} не может быть пустым")
    if "\x00" in raw:
        raise _ArtifactError(f"{label} содержит NUL")
    if "\\" in raw:
        raise _ArtifactError(f"{label} не может содержать обратный слэш")
    if raw.startswith("/") or Path(raw).is_absolute():
        raise _ArtifactError(f"{label} не может быть абсолютным путём")
    segments = raw.split("/")
    for segment in segments:
        if segment in ("", ".", ".."):
            raise _ArtifactError(f"{label} содержит недопустимый сегмент {segment!r}")
        if len(segment.encode("utf-8")) > _MAX_SEGMENT_BYTES:
            raise _ArtifactError(f"{label} содержит слишком длинное имя сегмента")
    return raw


def validate_destination(raw: object) -> str:
    """Validate a configured destination path relative to ``work_dir``."""
    return _validate_relative_path(raw, "путь назначения")


def validate_filename(raw: object) -> str:
    """Validate one ComfyUI output filename as a safe basename."""
    filename = _require_text(raw, "filename")
    if "/" in filename or "\\" in filename:
        raise _ArtifactError("filename не может содержать разделители пути")
    if filename in (".", ".."):
        raise _ArtifactError("filename не может быть . или ..")
    if len(filename.encode("utf-8")) > _MAX_SEGMENT_BYTES:
        raise _ArtifactError("filename слишком длинный")
    return filename


def validate_subfolder(raw: object) -> str:
    """Validate one ComfyUI output subfolder as a safe relative path."""
    return _validate_relative_path(raw, "subfolder", allow_empty=True)


def parse_artifact(
    raw: object,
    *,
    require_output: bool = True,
    allow_defaults: bool = False,
) -> _Artifact:
    """Validate the ``{filename, subfolder, type}`` structure of an output."""
    if not isinstance(raw, Mapping):
        raise _ArtifactError("ссылка на выход ComfyUI должна быть словарём")
    required = ("filename", "subfolder", "type")
    if "filename" not in raw or (not allow_defaults and any(key not in raw for key in required)):
        raise _ArtifactError("ссылка на выход должна содержать filename, subfolder и type")
    filename = validate_filename(raw.get("filename"))
    raw_subfolder = raw.get("subfolder", "")
    if raw_subfolder is None and allow_defaults:
        raw_subfolder = ""
    subfolder = validate_subfolder(raw_subfolder)
    folder_type = raw.get("type", "output" if allow_defaults else None)
    if folder_type is None and allow_defaults:
        folder_type = "output"
    if not isinstance(folder_type, str) or not folder_type.strip():
        raise _ArtifactError("type выхода должен быть непустой строкой")
    if require_output and folder_type != "output":
        raise _ArtifactError("скачивать разрешено только выходы с type=output")
    return _Artifact(filename=filename, subfolder=subfolder, type=folder_type)


def resolve_destination(work_dir: Path, relative: str) -> Path:
    """Resolve one relative destination and prove it stays inside *work_dir*."""
    try:
        root = work_dir.resolve(strict=False)
        candidate = (root / relative).resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as ex:
        raise _ArtifactError(f"не удалось разрешить путь назначения {relative!r}: {ex}") from ex
    if candidate == root or not candidate.is_relative_to(root):
        raise _ArtifactError(f"путь назначения выходит за work_dir: {relative!r}")
    return candidate


def parse_output_destination(
    value: object, suffix: str, label: str = "config.output"
) -> str | None:
    """Validate an optional safe relative destination with the required suffix."""
    if value is None:
        return None
    try:
        relative = validate_destination(value)
    except _ArtifactError as ex:
        raise _ArtifactError(f"{label}: {ex}") from ex
    if Path(relative).suffix.lower() != suffix:
        raise _ArtifactError(f"{label} должен иметь расширение {suffix}")
    return relative


def resolve_work_destination(work_dir: Path, relative: str) -> Path:
    """Resolve a destination inside *work_dir* and reject symlink components."""
    target = resolve_destination(work_dir, relative)
    current = work_dir.resolve(strict=False)
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            raise _ArtifactError(f"путь назначения не должен быть symlink: {relative}")
    return target


def _error_status(error: BaseException) -> int | None:
    """Return an explicit or message-prefix HTTP status of *error*, if any."""
    for raw in (
        getattr(error, "status_code", None),
        getattr(getattr(error, "response", None), "status_code", None),
    ):
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
    match = _PREFIX_STATUS_RE.search(str(error))
    return int(match.group(1)) if match is not None else None


def is_permanent_comfy_error(error: BaseException) -> bool:
    """Return whether a ComfyUI failure is permanent (4xx / bad address).

    An explicit HTTP status wins over response-body markers: 5xx and
    retryable 408/425/429 stay transient even when the body says ``forbidden``.
    """
    status = _error_status(error)
    if status is not None:
        return 400 <= status < 500 and status not in _RETRYABLE_STATUSES
    message = str(error).lower()
    return any(
        marker in message
        for marker in (
            "отверг workflow",
            "неверный адрес",
            "invalid url",
            "invalid workflow",
            "permission denied",
            "unauthorized",
            "forbidden",
        )
    )


def is_retryable_comfy_error(error: BaseException) -> bool:
    """Return whether *error* represents a transient ComfyUI failure."""
    return not is_permanent_comfy_error(error)


def is_finite_number(value: object) -> TypeGuard[int | float]:
    """Return whether *value* is a finite non-bool number."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return math.isfinite(float(value))


def nonblank_text(value: object) -> str | None:
    """Return a stripped non-empty string or ``None``."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def require_mapping(value: object, label: str) -> Mapping[str, Any]:
    """Require a mapping config section or raise a permanent cube error."""
    if not isinstance(value, Mapping):
        raise CubePermanentError(f"{label} должен быть словарём")
    return value


def resolve_client(
    transport: Any,
    client: Any,
    client_factory: Callable[[ServerConnection], Any] | None,
    connection: ServerConnection,
    *,
    marker: str,
    default_factory: Callable[[ServerConnection], Any],
) -> tuple[Any, bool]:
    """Return the injected ComfyUI port and whether this call owns it."""
    if transport is not None:
        return transport, False
    if client is not None:
        if not callable(client) or hasattr(client, marker):
            return client, False
        return client(connection), True
    if client_factory is not None:
        return client_factory(connection), True
    return default_factory(connection), True


__all__ = [
    "_OWN_LABEL",
    "_Artifact",
    "_ArtifactError",
    "_ServerRef",
    "extract_server_ref",
    "is_finite_number",
    "is_permanent_comfy_error",
    "is_retryable_comfy_error",
    "nonblank_text",
    "parse_artifact",
    "parse_output_destination",
    "parse_server_ref",
    "require_mapping",
    "resolve_client",
    "resolve_destination",
    "resolve_work_destination",
    "validate_destination",
    "validate_filename",
    "validate_subfolder",
]
