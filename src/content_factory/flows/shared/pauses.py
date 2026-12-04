"""Pauses, alerts and runtime-state writes shared by supplier ticks.

The functions here are the write side of a tick: they store the pause of one
step, send at most one alert and update ``runtime_state`` for the stock
endpoint. The tick orchestration itself lives in :mod:`tick`.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from loguru import logger

from content_factory.config.settings import Settings
from content_factory.db.connection import connect
from content_factory.db.runtime_state import load_state, save_state
from content_factory.db.supplier_flow_state import (
    mark_success,
    pause_flow,
    read_flow_state,
    resume_flow,
)
from content_factory.schemas.config.runtime import RuntimeConfig
from content_factory.schemas.supplier.policy import FailureAction
from content_factory.schemas.supplier.runtime import FlowState
from content_factory.services.supplier import (
    alert_result,
    classify_failure,
    record_download,
)


def read_pause(db_path: Path, flow: str, now: datetime) -> FlowState | None:
    """Return the stored pause of ``flow`` while it still blocks the tick.

    Args:
        db_path: Path to the operational database.
        flow: Name of the flow.
        now: Current aware UTC time.

    Returns:
        The state with ``paused_until`` in the future, or ``None`` when the
        step may run.
    """
    connection = connect(db_path)
    try:
        state = read_flow_state(connection, flow)
    finally:
        connection.close()
    if state is None or state.paused_until is None or now >= state.paused_until:
        return None
    return state


def apply_failure(
    db_path: Path,
    flow: str,
    *,
    error: Exception,
    settings: Settings,
    runtime: RuntimeConfig,
    now: datetime,
    incident_id: str | None = None,
) -> FailureAction:
    """Map one crashed tick to its pause and alert.

    Args:
        db_path: Path to the operational database.
        flow: Name of the failed flow.
        error: Exception caught by the tick.
        settings: Settings with the bot token and the target chat.
        runtime: Runtime limits with the tick interval and alert cooldown.
        now: Current aware UTC time.
        incident_id: Stored incident of the same failure, if any.

    Returns:
        The action that was applied; a network retry has no pause and no
        alert, so the caller can journal it as an empty tick.
    """
    connection = connect(db_path)
    try:
        state = load_state(connection)
    finally:
        connection.close()
    action = classify_failure(error, captcha_streak=state.captcha_streak)
    apply_action(
        db_path,
        flow,
        action=action,
        settings=settings,
        runtime=runtime,
        now=now,
        incident_id=incident_id,
    )
    return action


def apply_action(
    db_path: Path,
    flow: str,
    *,
    action: FailureAction,
    settings: Settings,
    runtime: RuntimeConfig,
    now: datetime,
    delta: int = 0,
    incident_id: str | None = None,
) -> None:
    """Store the pause of ``flow`` and send its alert, if the policy asks.

    The pause and the alert share one connection. The alert text always names
    the project, the cause, the last success, the delta and the next run, so
    an operator can judge the tick without opening the logs.

    Args:
        db_path: Path to the operational database.
        flow: Name of the paused flow.
        action: Pause, alert kind and reason from the failure policy.
        settings: Settings with the bot token and the target chat.
        runtime: Runtime limits with the tick interval and alert cooldown.
        now: Current aware UTC time.
        delta: Change against the previous tick for the alert text.
        incident_id: Stored incident of the same failure, if any.
    """
    interval = action.pause_seconds if action.pause_seconds > 0 else runtime.run.interval
    next_run_at = now + timedelta(seconds=interval)
    connection = connect(db_path)
    try:
        state = load_state(connection)
        current = read_flow_state(connection, flow)
        last_success = None if current is None else current.last_success_at
        if last_success is None:
            last_success = state.last_production_at
        if action.pause_seconds > 0:
            pause_flow(
                connection,
                flow,
                until=next_run_at,
                reason=action.reason,
                now=now,
            )
            logger.bind(flow=flow, paused_until=next_run_at, reason=action.reason).warning(
                "Шаг {} на паузе до {}: {}",
                flow,
                next_run_at,
                action.reason,
            )
        if action.alert is not None:
            state = alert_result(
                connection,
                state,
                kind=action.alert,
                reason=action.reason,
                last_success_at=last_success,
                delta=delta,
                next_run_at=next_run_at,
                settings=settings,
                runtime=runtime,
                now=now,
                incident_id=incident_id,
            )
            save_state(connection, state)
    finally:
        connection.close()


def mark_tick_success(db_path: Path, flow: str, now: datetime) -> None:
    """Store the success moment of a tick that moved work.

    Args:
        db_path: Path to the operational database.
        flow: Name of the flow.
        now: Current aware UTC time.
    """
    connection = connect(db_path)
    try:
        mark_success(connection, flow, now=now)
    finally:
        connection.close()


def record_production(db_path: Path, *, produced: int, now: datetime) -> None:
    """Fold one download tick into ``runtime_state`` for the stock endpoint.

    Args:
        db_path: Path to the operational database.
        produced: Downloaded rows of the tick.
        now: Current aware UTC time.
    """
    connection = connect(db_path)
    try:
        state = load_state(connection)
        save_state(connection, record_download(state, produced=produced, now=now))
    finally:
        connection.close()


def clear_pause(db_path: Path, flow: str, now: datetime) -> None:
    """Lift the pause of ``flow`` after a manual run reached its work.

    Args:
        db_path: Path to the operational database.
        flow: Name of the flow.
        now: Current aware UTC time.
    """
    connection = connect(db_path)
    try:
        resume_flow(connection, flow, now=now)
    finally:
        connection.close()


__all__ = [
    "apply_action",
    "apply_failure",
    "clear_pause",
    "mark_tick_success",
    "read_pause",
    "record_production",
]
