"""Settings and reports of one manual supplier run session.

A session is supplier-agnostic: it takes the hard worker ceiling, the accepted
units per rented server and the run limits from ``GENERATOR_*`` settings, and
reports how many units it accepted, rejected or failed for every group of
suppliers sharing one server profile.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

SESSION_DEPLOYMENT = "supplier_session/supplier_session"
"""Deployment that runs the same session core manually or by schedule."""


class SessionSettings(BaseModel):
    """Bounded settings of one manual supplier run session."""

    model_config = ConfigDict(frozen=True)

    max_servers: int = Field(default=1, ge=1, le=10)
    items_per_server: int = Field(default=1, ge=1, le=1000)
    session_max_minutes: float = Field(default=60, gt=0)
    session_max_rejects: int = Field(default=10, ge=0)
    session_max_cost_cents: int = Field(default=0, ge=0)

    @classmethod
    def from_generator(cls, generator: Any) -> SessionSettings:
        """Build the session settings from the loaded generator settings."""
        return cls(
            max_servers=generator.max_servers,
            items_per_server=generator.items_per_server,
            session_max_minutes=generator.session_max_minutes,
            session_max_rejects=generator.session_max_rejects,
            session_max_cost_cents=generator.session_max_cost_cents,
        )


class SessionStop(StrEnum):
    """Reason why a session stopped issuing new work."""

    EMPTY = "empty"
    TARGET = "target"
    TIME = "time_limit"
    COST = "cost_limit"
    REJECTS = "rejects_limit"
    NO_WORK = "no_work"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class SessionGroupReport:
    """Outcome of one group of suppliers sharing a server profile."""

    profile: str
    suppliers: tuple[str, ...]
    need_accepted: int
    workers: int
    accepted: int = 0
    rejected: int = 0
    failed: int = 0
    stop_reason: SessionStop | None = None


@dataclass(frozen=True, slots=True)
class SessionReport:
    """Aggregate outcome of one supplier run session."""

    groups: tuple[SessionGroupReport, ...] = field(default_factory=tuple)

    @property
    def accepted(self) -> int:
        """Return accepted units of every group."""
        return sum(group.accepted for group in self.groups)

    @property
    def rejected(self) -> int:
        """Return rejected units of every group."""
        return sum(group.rejected for group in self.groups)

    @property
    def failed(self) -> int:
        """Return permanently failed units of every group."""
        return sum(group.failed for group in self.groups)

    @property
    def need_accepted(self) -> int:
        """Return the accepted units the groups were missing at start."""
        return sum(group.need_accepted for group in self.groups)

    @property
    def workers(self) -> int:
        """Return workers started across every group."""
        return sum(group.workers for group in self.groups)

    @property
    def stop_reasons(self) -> tuple[SessionStop, ...]:
        """Return distinct group stop reasons in declaration order."""
        reasons: list[SessionStop] = []
        for group in self.groups:
            if group.stop_reason is not None and group.stop_reason not in reasons:
                reasons.append(group.stop_reason)
        return tuple(reasons)

    @property
    def code(self) -> str:
        """Return the stable flow result code of the session."""
        reasons = self.stop_reasons
        if self.failed > 0 or SessionStop.FAILED in reasons:
            return "failed"
        if not self.groups:
            return "skipped"
        if all(group.stop_reason is SessionStop.EMPTY for group in self.groups):
            return "empty"
        if self.rejected > 0 or any(
            reason in {SessionStop.TIME, SessionStop.COST, SessionStop.REJECTS}
            for reason in reasons
        ):
            return "limit"
        return "done"


__all__ = [
    "SESSION_DEPLOYMENT",
    "SessionGroupReport",
    "SessionReport",
    "SessionSettings",
    "SessionStop",
]
