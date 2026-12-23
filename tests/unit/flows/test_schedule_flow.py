"""Contract of the shared schedule helper used by the recipe tick flows."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from content_factory.flows.schedule import flow as schedule_module


def test_scheduled_run_is_true_for_an_automatic_flow_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        schedule_module,
        "FlowRunContext",
        SimpleNamespace(get=lambda: SimpleNamespace(flow_run=SimpleNamespace(auto_scheduled=True))),
    )

    assert schedule_module.scheduled_run() is True


def test_scheduled_run_is_false_for_a_manual_flow_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        schedule_module,
        "FlowRunContext",
        SimpleNamespace(
            get=lambda: SimpleNamespace(flow_run=SimpleNamespace(auto_scheduled=False))
        ),
    )

    assert schedule_module.scheduled_run() is False


def test_scheduled_run_is_false_outside_prefect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(schedule_module, "FlowRunContext", SimpleNamespace(get=lambda: None))

    assert schedule_module.scheduled_run() is False
