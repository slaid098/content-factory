"""Types of the supplier failure policy."""

from __future__ import annotations

from dataclasses import dataclass

from content_factory.schemas.notify.alert import AlertKind


@dataclass(frozen=True, slots=True)
class FailureAction:
    """What one failed tick must do next.

    ``pause_seconds`` is the pause of the step before the next tick may run;
    zero means the next tick retries without a pause. ``alert`` is ``None``
    when the failure is expected and must stay silent.
    """

    pause_seconds: float
    alert: AlertKind | None
    reason: str


__all__ = ["FailureAction"]
