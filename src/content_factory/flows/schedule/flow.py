"""Whether the current flow run was started by a schedule."""

from __future__ import annotations

from prefect.context import FlowRunContext


def scheduled_run() -> bool:
    """Return True for an automatic schedule run, False for a manual one.

    A direct call outside a Prefect flow run is a manual run.
    """
    context = FlowRunContext.get()
    run = None if context is None else context.flow_run
    return bool(run is not None and run.auto_scheduled)


__all__ = ["scheduled_run"]
