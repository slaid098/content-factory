"""Runtime state updates of the supplier flows.

The state row is what ``/api/v1/stock`` and the UI read: the last production
moment, the captcha pause and the zero-production streak. The flows update it
in their own short-lived connection instead of keeping one open for the tick.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

from content_factory.schemas.state.state import RuntimeState


def record_captcha(state: RuntimeState, *, now: datetime, pause_seconds: float) -> RuntimeState:
    """Fold one captcha into the streak and the collector pause.

    Args:
        state: Current runtime state.
        now: Current aware UTC time.
        pause_seconds: How long the collector must stay paused.

    Returns:
        The state with an incremented streak and the new ``blocked_until``.
    """
    return replace(
        state,
        captcha_streak=state.captcha_streak + 1,
        captcha_blocked_until=now + timedelta(seconds=pause_seconds),
    )


def clear_captcha(state: RuntimeState) -> RuntimeState:
    """Reset the captcha streak after a window that reached the search.

    Args:
        state: Current runtime state.

    Returns:
        The state without a captcha streak or pause.
    """
    if state.captcha_streak == 0 and state.captcha_blocked_until is None:
        return state
    return replace(state, captcha_streak=0, captcha_blocked_until=None)


def record_download(state: RuntimeState, *, produced: int, now: datetime) -> RuntimeState:
    """Fold one download tick into the production moment and the zero streak.

    A tick that took rows and downloaded nothing increments ``zero_runs``; a
    tick with at least one downloaded file resets the streak. An empty queue
    must not call this function: it is not a production attempt.

    Args:
        state: Current runtime state.
        produced: Downloaded rows of the tick.
        now: Current aware UTC time.

    Returns:
        The updated state.
    """
    zero_runs = 0 if produced > 0 else state.zero_runs + 1
    return replace(state, last_production_at=now, zero_runs=zero_runs)


__all__ = ["clear_captcha", "record_captcha", "record_download"]
