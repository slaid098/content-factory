"""SSH access types of one rented generator server."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from content_factory.schemas.generator.server import ServerConnection


@dataclass(frozen=True, slots=True)
class SshKey:
    """One generated key pair: a private file locally and the public text."""

    private: Path
    public: str


class ServerShell(Protocol):
    """Remote file operations the encode-to-sample transition needs."""

    def run(self, connection: ServerConnection, command: str) -> str:
        """Run one remote command over key-only SSH and return stdout."""
        ...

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
