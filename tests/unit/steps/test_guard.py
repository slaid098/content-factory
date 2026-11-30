"""Pure guard: error and idle thresholds."""

from __future__ import annotations

from content_factory.schemas.steps.settings import (
    EMPTY_STATE,
    StepMode,
    StepName,
    StepSettings,
    StepState,
)
from content_factory.services.steps.guard import evaluate, trip_on_errors, trip_on_idle

_SETTINGS = StepSettings(
    profile_id="dating/profile_2",
    step=StepName.GENERATION,
    mode=StepMode.AUTO,
    target=20,
    refill_at=2,
    photo_target=0,
    photo_refill_at=0,
    limit=1,
    max_errors=3,
    max_idle_ticks=6,
)


def _state(*, errors: int = 0, idle: int = 0) -> StepState:
    return StepState(errors, idle, None, None, None, None, None)


def test_clean_state_continues() -> None:
    assert evaluate(_SETTINGS, EMPTY_STATE).reason is None


def test_error_below_threshold_continues() -> None:
    assert trip_on_errors(_SETTINGS, _state(errors=2)) is None


def test_error_threshold_trips() -> None:
    reason = trip_on_errors(_SETTINGS, _state(errors=3))

    assert reason is not None
    assert "3" in reason


def test_idle_below_threshold_continues() -> None:
    assert trip_on_idle(_SETTINGS, _state(idle=5)) is None


def test_idle_threshold_trips() -> None:
    reason = trip_on_idle(_SETTINGS, _state(idle=6))

    assert reason is not None
    assert "6" in reason


def test_error_wins_when_both_limits_are_reached() -> None:
    reason = evaluate(_SETTINGS, _state(errors=3, idle=6)).reason

    assert reason is not None
    assert "ошибок" in reason


def test_zero_limits_stop_immediately() -> None:
    settings = StepSettings(
        profile_id="dating/profile_2",
        step=StepName.GENERATION,
        mode=StepMode.AUTO,
        target=20,
        refill_at=2,
        photo_target=0,
        photo_refill_at=0,
        limit=1,
        max_errors=0,
        max_idle_ticks=0,
    )

    assert evaluate(settings, EMPTY_STATE).reason is not None
