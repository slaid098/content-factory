"""Pure guard of a production step.

The guard knows nothing about the database, the network or content quality:
it reads the counters of the state and the limits of the settings and returns
the first reason to stop the step. A ``None`` reason means the step continues.
"""

from __future__ import annotations

from content_factory.schemas.steps.settings import StepSettings, StepState, TripVerdict


def trip_on_errors(settings: StepSettings, state: StepState) -> str | None:
    """Return the stop reason when the profile failed too many ticks in a row.

    Args:
        settings: Guard limits of the profile and step.
        state: Current error counter.

    Returns:
        A reason when ``error_streak`` reaches ``max_errors``, otherwise
        ``None``.
    """
    if state.error_streak < settings.max_errors:
        return None
    return f"ошибок подряд: {state.error_streak} (порог {settings.max_errors})"


def trip_on_idle(settings: StepSettings, state: StepState) -> str | None:
    """Return the stop reason when the step produced nothing for too long.

    Args:
        settings: Guard limits of the profile and step.
        state: Current counter of ticks without progress.

    Returns:
        A reason when ``idle_ticks`` reaches ``max_idle_ticks``, otherwise
        ``None``.
    """
    if state.idle_ticks < settings.max_idle_ticks:
        return None
    return f"тиков без прогресса: {state.idle_ticks} (порог {settings.max_idle_ticks})"


def evaluate(settings: StepSettings, state: StepState) -> TripVerdict:
    """Return the first reached stop criterion of a profile and step.

    Errors are checked before idle ticks: a broken start is the more direct
    explanation when both limits are reached.

    Args:
        settings: Guard limits of the profile and step.
        state: Current counters.

    Returns:
        ``TripVerdict`` with the reason, or with ``None`` to continue.
    """
    return TripVerdict(trip_on_errors(settings, state) or trip_on_idle(settings, state))


__all__ = ["evaluate", "trip_on_errors", "trip_on_idle"]
