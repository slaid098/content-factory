"""Text, assembly and schedule flow wiring: one queue tick per run."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from content_factory.flows.assembly_batch import flow as assembly_module
from content_factory.flows.schedule import flow as schedule_module
from content_factory.flows.text_batch import flow as text_module
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.steps.settings import StepName
from content_factory.services.generator.queue import TickReport

_RUNTIME = SimpleNamespace(generator=GeneratorConfig(target=20, refill_at=2))


class _Settings:
    data_dir = Path("/tmp/app-data")


class _Connection:
    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


def _patch_common(monkeypatch: pytest.MonkeyPatch, *, scheduled: bool) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    connection = _Connection()

    monkeypatch.setattr(text_module, "get_settings", lambda: _Settings())
    monkeypatch.setattr(text_module, "prepare_data_dirs", lambda settings: None)
    monkeypatch.setattr(text_module, "load_runtime_config", lambda path: _RUNTIME)
    monkeypatch.setattr(
        text_module,
        "load_generator_settings",
        lambda: SimpleNamespace(output_dir=Path("/tmp/generated"), model="m", judge_model="j"),
    )
    monkeypatch.setattr(text_module, "make_text_handler", lambda settings: "text-handler")
    monkeypatch.setattr(text_module, "connect", lambda path: connection)
    seen["connection"] = connection
    monkeypatch.setattr(
        text_module,
        "scheduled_run",
        lambda: scheduled,
    )

    def fake_tick(*args: Any, **kwargs: Any) -> TickReport:
        seen["args"] = args
        seen["kwargs"] = kwargs
        seen["connection"] = connection
        return TickReport(step=kwargs["step"], claimed=1, advanced=1)

    monkeypatch.setattr(text_module, "tick", fake_tick)
    return seen


def test_text_flow_runs_one_tick_and_returns_its_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _patch_common(monkeypatch, scheduled=True)

    result = text_module.text_batch.fn()

    assert result == "done:1"
    assert seen["kwargs"]["step"] is StepName.TEXT
    assert seen["kwargs"]["data_dir"] == _Settings.data_dir
    assert seen["kwargs"]["output_dir"] == Path("/tmp/generated")
    assert seen["kwargs"]["scheduled"] is True
    assert seen["kwargs"]["handler"] == "text-handler"
    assert seen["connection"].closed == 1


def test_text_flow_honours_an_explicit_manual_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _patch_common(monkeypatch, scheduled=True)

    result = text_module.text_batch.fn(scheduled_tick=False)

    assert result == "done:1"
    assert seen["kwargs"]["scheduled"] is False


def test_assembly_flow_runs_one_assembly_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _patch_common(monkeypatch, scheduled=False)
    monkeypatch.setattr(assembly_module, "get_settings", lambda: _Settings())
    monkeypatch.setattr(assembly_module, "prepare_data_dirs", lambda settings: None)
    monkeypatch.setattr(assembly_module, "load_runtime_config", lambda path: _RUNTIME)
    monkeypatch.setattr(
        assembly_module,
        "load_generator_settings",
        lambda: SimpleNamespace(output_dir=Path("/tmp/generated"), model="m", judge_model="j"),
    )
    monkeypatch.setattr(assembly_module, "connect", lambda path: seen["connection"])
    monkeypatch.setattr(assembly_module, "scheduled_run", lambda: False)
    monkeypatch.setattr(
        assembly_module,
        "make_assembly_handler",
        lambda data_dir: "assembly-handler",
    )

    def fake_tick(*args: Any, **kwargs: Any) -> TickReport:
        seen["kwargs"] = kwargs
        return TickReport(step=kwargs["step"], claimed=1, advanced=1)

    monkeypatch.setattr(assembly_module, "tick", fake_tick)

    result = assembly_module.assembly_batch.fn()

    assert result == "done:1"
    assert seen["kwargs"]["step"] is StepName.ASSEMBLY
    assert seen["kwargs"]["scheduled"] is False
    assert seen["kwargs"]["handler"] == "assembly-handler"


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
