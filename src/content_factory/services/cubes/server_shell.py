"""Key-only SSH access and small file operations on a rented GPU server.

The H3 recipe encodes conditioning and latent artifacts inside ComfyUI, but
its loaders read only ``models/embeddings`` and ``input``. The transition
therefore moves files inside the container over SSH. Every rental gets its own
ed25519 key; the private key lives under ``<data_dir>/ssh`` and is deleted
with the server.
"""

from __future__ import annotations

import posixpath
import re
import shlex
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

from content_factory.exceptions.generator import (
    ShellConfigError,
    ShellError,
    ShellPermanentError,
    ShellTransientError,
)
from content_factory.schemas.generator.server import ServerConnection
from content_factory.schemas.generator.ssh import ServerShell, SshKey
from content_factory.services.cubes.server_keys import SshKeyStore, safe_stem

COMFY_OUTPUT_DIR = "/workspace/ComfyUI/output"
COMFY_EMBEDDINGS_DIR = "/workspace/ComfyUI/models/embeddings"
COMFY_INPUT_DIR = "/workspace/ComfyUI/input"
_REMOTE_ROOTS = (COMFY_OUTPUT_DIR, COMFY_EMBEDDINGS_DIR, COMFY_INPUT_DIR)
_SSH_TIMEOUT = 30.0
_DETAIL_LIMIT = 500
_PERMANENT_MARKERS = (
    "permission denied",
    "operation not permitted",
    "authentication failed",
    "unauthorized",
    "forbidden",
    "access denied",
    "read-only file system",
    "host key verification failed",
    "remote host identification has changed",
)
_CLIENT_ERROR = re.compile(r"\b4\d{2}\b")
_HOST_KEY_RE = re.compile(
    r"^(?:ssh-(?:rsa|ed25519|dss)|ecdsa-sha2-nistp(?:256|384|521))"
    r"\s+[A-Za-z0-9+/]+={0,2}(?:\s+\S.*)?$"
)
_SAFE_PATTERN_PART = re.compile(r"^[A-Za-z0-9._-]+$")


class SshServerShell:
    """OpenSSH-backed implementation of the server shell."""

    def __init__(
        self,
        *,
        timeout: float = _SSH_TIMEOUT,
        run: Callable[[Sequence[str], float], subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        """Store the command timeout and an optional process runner for tests."""
        self._timeout = timeout
        self._run = run or _run_process

    def run(self, connection: ServerConnection, command: str) -> str:
        """Run one remote command over key-only SSH and return stdout."""
        return self._execute(connection, command)

    def newest(
        self,
        connection: ServerConnection,
        directory: str,
        prefix: str,
        suffix: str,
    ) -> str | None:
        """Return the newest matching artifact path, or ``None``."""
        root = _require_root(directory)
        pattern = f"{root}/{_pattern_part(prefix, 'prefix')}_*{_pattern_part(suffix, 'suffix')}"
        command = f"ls -1t -- {pattern} 2>/dev/null | head -n 1"
        output = self._execute(connection, command).strip()
        if not output:
            return None
        return validate_remote_path(output)

    def exists(self, connection: ServerConnection, path: str) -> bool:
        """Return whether the remote path exists."""
        target = validate_remote_path(path)
        try:
            self._execute(connection, f"test -e -- {shlex.quote(target)}")
        except ShellTransientError:
            return False
        return True

    def move(self, connection: ServerConnection, source: str, destination: str) -> None:
        """Move *source* over *destination* after creating its directory."""
        origin = validate_remote_path(source)
        target = validate_remote_path(destination)
        parent = posixpath.dirname(target)
        command = (
            f"mkdir -p -- {shlex.quote(parent)} && "
            f"mv -f -- {shlex.quote(origin)} {shlex.quote(target)}"
        )
        self._execute(connection, command)

    def _execute(self, connection: ServerConnection, command: str) -> str:
        """Run one remote command over key-only SSH and return stdout."""
        key = connection.ssh_key
        if not connection.ssh_host or connection.ssh_port is None or not key:
            raise ShellConfigError("у сервера нет ssh_host/ssh_port/ssh_key")
        if not Path(key).is_file():
            raise ShellConfigError(f"файл SSH-ключа {key!r} не найден")
        known_hosts, strict = _known_hosts(connection, key)
        argv = [
            "ssh",
            "-i",
            key,
            "-p",
            str(connection.ssh_port),
            "-o",
            "BatchMode=yes",
            "-o",
            f"StrictHostKeyChecking={'yes' if strict else 'accept-new'}",
            "-o",
            f"UserKnownHostsFile={known_hosts}",
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            "-o",
            "HashKnownHosts=no",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            f"ConnectTimeout={max(1, int(self._timeout))}",
            "--",
            f"{connection.ssh_user or 'root'}@{connection.ssh_host}",
            command,
        ]
        try:
            completed = self._run(argv, self._timeout)
        except FileNotFoundError as ex:
            raise ShellPermanentError("ssh недоступен в контейнере фабрики") from ex
        except subprocess.TimeoutExpired as ex:
            raise ShellTransientError(f"ssh не ответил за {self._timeout:g} с") from ex
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()[:_DETAIL_LIMIT]
            raise _failure(completed.returncode, detail)
        return completed.stdout or ""


def validate_remote_path(path: str) -> str:
    """Normalize one remote path and prove it stays inside a ComfyUI root."""
    if "\x00" in path:
        raise ShellPermanentError("путь на сервере содержит NUL")
    normalized = posixpath.normpath(path)
    if not any(normalized == root or normalized.startswith(f"{root}/") for root in _REMOTE_ROOTS):
        raise ShellPermanentError(f"путь вне каталогов ComfyUI: {path!r}")
    return normalized


def _failure(returncode: int, detail: str) -> ShellError:
    """Classify one failed SSH command as permanent or transient."""
    lowered = detail.lower()
    if any(marker in lowered for marker in _PERMANENT_MARKERS) or _CLIENT_ERROR.search(lowered):
        return ShellPermanentError(f"ssh отказал (код {returncode}): {detail}")
    return ShellTransientError(f"ssh команда завершилась с кодом {returncode}: {detail}")


def _require_root(directory: str) -> str:
    """Accept only one exact ComfyUI root as a listing directory."""
    normalized = posixpath.normpath(directory)
    if normalized not in _REMOTE_ROOTS:
        raise ShellPermanentError(f"недопустимый каталог сервера: {directory!r}")
    return normalized


def _pattern_part(value: str, label: str) -> str:
    """Reject a glob fragment that could leave the listed directory.

    The fragment must stay a safe literal so the only unquoted ``*`` in the
    remote command is the glob itself.
    """
    if not value or not _SAFE_PATTERN_PART.fullmatch(value):
        raise ShellPermanentError(f"{label} артефакта недопустим: {value!r}")
    return value


def _known_hosts(connection: ServerConnection, key: str) -> tuple[Path, bool]:
    """Pin the expected host key and return the file and strict mode.

    The file lives next to the per-rental private key, that is under
    ``<data_dir>/ssh/known_hosts``. Without a provider-supplied key the first
    connection uses ``accept-new``: OpenSSH records the key, and any later
    connection that meets a different key is rejected.
    """
    path = Path(key).with_name("known_hosts")
    pattern = _host_pattern(connection)
    expected = connection.ssh_host_key.strip()
    if expected and not _HOST_KEY_RE.fullmatch(expected):
        raise ShellPermanentError("ожидаемый host key сервера имеет неверный формат")
    pinned = _pinned_keys(path, pattern)
    if expected:
        expected_id = _key_id(expected)
        if pinned and expected_id not in pinned:
            raise ShellPermanentError(
                f"host key {pattern} не совпадает с ожидаемым — соединение отклонено"
            )
        if expected_id not in pinned:
            _append_known_host(path, pattern, expected)
        return path, True
    return path, bool(pinned)


def _host_pattern(connection: ServerConnection) -> str:
    """Return the known_hosts host pattern of the SSH endpoint."""
    if connection.ssh_port is None or connection.ssh_port == 22:
        return connection.ssh_host
    return f"[{connection.ssh_host}]:{connection.ssh_port}"


def _pinned_keys(path: Path, pattern: str) -> set[str]:
    """Return the key identifiers already pinned for *pattern*."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return set()
    except OSError as ex:
        raise ShellConfigError(f"не удалось прочитать known_hosts {path}: {ex}") from ex
    keys: set[str] = set()
    for line in lines:
        fields = line.split()
        if len(fields) >= 3 and not line.lstrip().startswith("#") and fields[0] == pattern:
            keys.add(f"{fields[1]} {fields[2]}")
    return keys


def _key_id(key: str) -> str:
    """Return ``type base64`` of a host key without its optional comment."""
    fields = key.split()
    return f"{fields[0]} {fields[1]}"


def _append_known_host(path: Path, pattern: str, key: str) -> None:
    """Append one host key to the persistent known_hosts file."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
        prefix = "" if not existing or existing.endswith("\n") else "\n"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{prefix}{pattern} {key}\n")
        path.chmod(0o600)
    except OSError as ex:
        raise ShellConfigError(f"не удалось записать known_hosts {path}: {ex}") from ex


def _run_process(
    argv: Sequence[str],
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    """Run one local process without a shell."""
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


__all__ = [
    "COMFY_EMBEDDINGS_DIR",
    "COMFY_INPUT_DIR",
    "COMFY_OUTPUT_DIR",
    "ServerShell",
    "ShellConfigError",
    "ShellError",
    "ShellPermanentError",
    "ShellTransientError",
    "SshKey",
    "SshKeyStore",
    "SshServerShell",
    "safe_stem",
    "validate_remote_path",
]
