"""Prefect adapter that starts a deployment run of one step tick."""

from __future__ import annotations

from typing import Any

from prefect.deployments import run_deployment


def start_tick_deployment(
    deployment: str,
    *,
    parameters: dict[str, object],
    timeout: int,
) -> Any:
    """Start one deployment run without waiting for its completion."""
    return run_deployment(deployment, parameters=parameters, timeout=timeout)


__all__ = ["start_tick_deployment"]
