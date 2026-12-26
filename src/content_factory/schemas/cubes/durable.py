"""Durable server and adoption records shared by GPU generator cubes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class AdoptResult:
    """Outcome of checking and registering a persisted server link."""

    status: str
    reason: str = ""
    link: dict[str, Any] | None = None
    provider: Any = None
    journal: Any = None
    server_id: str | None = None

    @property
    def ok(self) -> bool:
        """Return whether the server may be used by the current batch."""
        return self.status == "ok"


@dataclass(slots=True)
class TrackedServer:
    """One server owned by the current pass and its teardown handles."""

    link: dict[str, Any]
    provider: Any = None
    journal: Any = None
    session: Any = None
    adopted: bool = True
    server_id: str | None = None
    validated: bool = False
    retain: bool = False
    lease_until: float | None = None


__all__ = ["AdoptResult", "TrackedServer"]
