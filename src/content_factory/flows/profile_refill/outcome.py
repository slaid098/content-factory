"""Guard outcome shared by the generation and uniq halves of a refill tick."""

from __future__ import annotations

from datetime import datetime

from loguru import logger

from content_factory.db.steps import get_state
from content_factory.schemas.database.port import Connection
from content_factory.schemas.steps.settings import (
    StepSettings,
    TickOutcome,
    TripVerdict,
    step_value,
)
from content_factory.services.steps import record_tick


def success_outcome(
    connection: Connection,
    settings: StepSettings,
    grew: bool,
) -> TickOutcome:
    """Return ``IDLE`` when a started batch did not raise the stock since the last tick.

    The first observed tick has no baseline in the state and counts as a
    success.
    """
    state = get_state(connection, settings.profile_id, settings.step)
    if state.last_tick_at is None or grew:
        return TickOutcome.SUCCESS
    return TickOutcome.IDLE


__all__ = ["success_outcome"]


def record(
    connection: Connection,
    settings: StepSettings,
    outcome: TickOutcome,
    now: datetime,
    *,
    error: str | None = None,
) -> TripVerdict:
    """Record one tick and log a trip with its profile, step and reason."""
    verdict = record_tick(connection, settings, outcome, now=now, error=error)
    if verdict.reason is not None:
        step_id = step_value(settings.step)
        logger.bind(
            profile_id=settings.profile_id,
            step=step_id,
            reason=verdict.reason,
        ).warning(
            "Шаг {} профиля {} остановлен: {}",
            step_id,
            settings.profile_id,
            verdict.reason,
        )
    return verdict


__all__ = ["record", "success_outcome"]
