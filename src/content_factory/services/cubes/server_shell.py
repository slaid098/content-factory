"""Key-only SSH access and small file operations on a rented GPU server.

The H3 recipe encodes conditioning and latent artifacts inside ComfyUI, but
its loaders read only ``models/embeddings`` and ``input``. The transition
therefore moves files inside the container over SSH. Every rental gets its own
ed25519 key; the private key lives under ``<data_dir>/ssh`` and is deleted
with the server.
"""

from __future__ import annotations

import os
import posixpath
import re
import shlex
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from loguru import logger

from content_factory.schemas.generator.server import ServerConnection

COMFY_OUTPUT_DIR = "/workspace/ComfyUI/output"
COMFY_EMBEDDINGS_DIR = "/workspace/ComfyUI/models/embeddings"
COMFY_INPUT_DIR = "/workspace/ComfyUI/input"
_REMOTE_ROOTS = (COMFY_OUTPUT_DIR, COMFY_EMBEDDINGS_DIR, COMFY_INPUT_DIR)
_SAFE_STEM = re.compile(r"[^A-Za-z0-9_.-]+")
_KEY_TIMEOUT = 30.0


class ShellError(Exception):
    """Base failure of a remote shell operation."""


class ShellTransientError(ShellError):
    """A network or remote command failure that may pass on retry."""


class ShellPermanentError(ShellError):
    """A local configuration or protocol error that cannot heal by retry."""


class ShellConfigError(ShellTransientError):
    """The server link carries no usable SSH endpoint or key yet."""


class ServerShell(Protocol):
    """File operations the encode-to-sample transition needs on the server."""

    def newest(
        self,
        connection: ServerConnection,
        directory: str,
        prefix: str,
        suffix: str,
    ) -> str | None:
        """Return the newest ``<prefix>_*<suffix>`` path in *directory*."""
        ...

    def exists(self, connection: ServerConnection, path: str) -> bool:
        """Return whether *path* exists on the server."""
        ...

    def move(self, connection: ServerConnection, source: str, destination: str) -> None:
        """Move *source* over *destination*, creating the destination dir."""
        ...


@dataclass(frozen=True, slots=True)
class SshKey:
    """One generated key pair: private file locally and public text."""

    private: Path
    public: str


def safe_stem(value: str) -> str:
    """Return a filesystem-safe stem of a contract id or prefix."""
    stem = _SAFE_STEM.sub("_", value).strip("._")
    return stem or "server"


class SshKeyStore:
    """Per-rental ed25519 keys shared by rentals and SSH transitions."""

    def __init__(
        self,
        directory: Path,
        *,
        keygen: Callable[[Path], SshKey] | None = None,
    ) -> None:
        """Store the key directory and an optional hermetic generator."""
        self._directory = directory
        self._keygen = keygen

    @property
    def directory(self) -> Path:
        """Return the key directory of this data directory."""
        return self._directory

    def path_for(self, contract_id: str) -> Path:
        """Return the final private-key path of *contract_id*."""
        return self._directory / f"{safe_stem(contract_id)}.key"

    def create(self) -> SshKey:
        """Generate one pending key pair under a collision-free name."""
        self._ensure_directory()
        generator = self._keygen or _run_keygen
        key = generator(self._directory / f"pending-{os.urandom(8).hex()}")
        _chmod_private(key.private)
        return key

    def finalize(self, key: SshKey, contract_id: str) -> str:
        """Rename a pending private key to its contract name and drop the pub."""
        target = self.path_for(contract_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        Path(key.private).replace(target)
        _chmod_private(target)
        _delete_path(Path(f"{key.private}.pub"))
        return str(target)

    def delete(self, path: str | Path | None) -> None:
        """Delete one private key and its public half, best effort."""
        if path is None:
            return
        private = Path(path)
        _delete_path(private)
        _delete_path(Path(f"{private}.pub"))

    def sweep(self, keep: set[str]) -> None:
        """Delete keys whose contract is no longer unfinished and pending keys."""
        try:
            entries = list(self._directory.glob("*.key"))
        except OSError:
            return
        stems = {safe_stem(contract) for contract in keep}
        for entry in entries:
            if entry.stem in stems and not entry.stem.startswith("pending-"):
                continue
            self.delete(entry)

    def _ensure_directory(self) -> None:
        """Create the key directory readable only by the factory user."""
        self._directory.mkdir(parents=True, exist_ok=True)
        try:
            self._directory.chmod(0o700)
        except OSError as ex:  # noqa: BLE001 — a stricter mode is best effort
            logger.bind(path=str(self._directory), error=str(ex)).warning(
                "Не удалось выставить режим 0700 на каталог SSH-ключей: {}", ex
            )


class SshServerShell:
    """OpenSSH-backed implementation of the server shell."""

    def __init__(
        self,
        *,
        timeout: float = _KEY_TIMEOUT,
        run: Callable[[Sequence[str], float], subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        """Store the command timeout and an optional process runner for tests."""
        self._timeout = timeout
        self._run = run or _run_process

    def newest(
        self,
        connection: ServerConnection,
        directory: str,
        prefix: str,
        suffix: str,
    ) -> str | None:
        """Return the newest matching artifact path, or ``None``."""
        root = _require_root(directory)
        pattern = f"{root}/{prefix}_*{suffix}"
        command = f"ls -1t -- {shlex.quote(pattern)} 2>/dev/null | head -n 1"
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
        argv = [
            "ssh",
            "-i",
            key,
            "-p",
            str(connection.ssh_port),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            f"ConnectTimeout={max(1, int(self._timeout))}",
            "--",
            f"root@{connection.ssh_host}",
            command,
        ]
        try:
            completed = self._run(argv, self._timeout)
        except FileNotFoundError as ex:
            raise ShellPermanentError("ssh недоступен в контейнере фабрики") from ex
        except subprocess.TimeoutExpired as ex:
            raise ShellTransientError(f"ssh не ответил за {self._timeout:g} с") from ex
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()[:_HTTP_LIMIT]
            raise ShellTransientError(
                f"ssh команда завершилась с кодом {completed.returncode}: {detail}"
            )
        return completed.stdout or ""


def validate_remote_path(path: str) -> str:
    """Normalize one remote path and prove it stays inside a ComfyUI root."""
    if "\x00" in path:
        raise ShellPermanentError("путь на сервере содержит NUL")
    normalized = posixpath.normpath(path)
    if not any(normalized == root or normalized.startswith(f"{root}/") for root in _REMOTE_ROOTS):
        raise ShellPermanentError(f"путь вне каталогов ComfyUI: {path!r}")
    return normalized


def _require_root(directory: str) -> str:
    """Accept only one exact ComfyUI root as a listing directory."""
    normalized = posixpath.normpath(directory)
    if normalized not in _REMOTE_ROOTS:
        raise ShellPermanentError(f"недопустимый каталог сервера: {directory!r}")
    return normalized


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


def _run_keygen(path: Path) -> SshKey:
    """Generate one ed25519 key pair with ``ssh-keygen``."""
    try:
        completed = subprocess.run(
            [
                "ssh-keygen",
                "-q",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                "content-factory",
                "-f",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=_KEY_TIMEOUT,
            check=False,
        )
    except FileNotFoundError as ex:
        raise ShellPermanentError("ssh-keygen недоступен в контейнере фабрики") from ex
    except subprocess.TimeoutExpired as ex:
        raise ShellTransientError("ssh-keygen не завершился вовремя") from ex
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()[:500]
        raise ShellTransientError(f"ssh-keygen завершился с кодом {completed.returncode}: {detail}")
    public_path = Path(f"{path}.pub")
    try:
        public = public_path.read_text(encoding="utf-8").strip()
    except OSError as ex:
        raise ShellTransientError(
            f"не удалось прочитать публичный ключ {public_path}: {ex}"
        ) from ex
    if not public:
        raise ShellTransientError("ssh-keygen создал пустой публичный ключ")
    return SshKey(private=path, public=public)


def _chmod_private(path: Path) -> None:
    """Restrict one private key file to its owner."""
    try:
        path.chmod(0o600)
    except OSError as ex:  # noqa: BLE001 — a stricter mode is best effort
        logger.bind(path=str(path), error=str(ex)).warning(
            "Не удалось выставить режим 0600 на SSH-ключ: {}", ex
        )


def _delete_path(path: Path) -> None:
    """Delete one file, ignoring a missing one and local permission errors."""
    try:
        path.unlink(missing_ok=True)
    except OSError as ex:  # noqa: BLE001 — a leftover key must not stop teardown
        logger.bind(path=str(path), error=str(ex)).warning(
            "Не удалось удалить файл SSH-ключа {}: {}", path, ex
        )


_HTTP_LIMIT = 500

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
