"""Per-rental SSH keys of the generator server cube."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

from loguru import logger

from content_factory.exceptions.generator import ShellPermanentError, ShellTransientError
from content_factory.schemas.generator.ssh import SshKey

_SAFE_STEM = re.compile(r"[^A-Za-z0-9_.-]+")
_KEY_TIMEOUT = 30.0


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
        self._keygen: Callable[[Path], SshKey] = keygen or _run_keygen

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
        key = self._keygen(self._directory / f"pending-{os.urandom(8).hex()}")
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
            entries = [*self._directory.glob("*.key"), *self._directory.glob("pending-*")]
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
        except OSError as ex:  # noqa: BLE001 - a stricter mode is best effort
            logger.bind(path=str(self._directory), error=str(ex)).warning(
                "Не удалось выставить режим 0700 на каталог SSH-ключей: {}", ex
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
    except OSError as ex:  # noqa: BLE001 - a stricter mode is best effort
        logger.bind(path=str(path), error=str(ex)).warning(
            "Не удалось выставить режим 0600 на SSH-ключ: {}", ex
        )


def _delete_path(path: Path) -> None:
    """Delete one file, ignoring a missing one and local permission errors."""
    try:
        path.unlink(missing_ok=True)
    except OSError as ex:  # noqa: BLE001 - a leftover key must not stop teardown
        logger.bind(path=str(path), error=str(ex)).warning(
            "Не удалось удалить файл SSH-ключа {}: {}", path, ex
        )


__all__ = ["SshKeyStore", "safe_stem"]
