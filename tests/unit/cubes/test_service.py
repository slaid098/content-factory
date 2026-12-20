"""Batch execution and protocol validation of the cube service."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from content_factory.exceptions.cubes import (
    CubeError,
    CubePermanentError,
    CubeTransientError,
)
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.services.cubes import (
    CubeRegistry,
    run_batch,
    run_cube,
)

_CONTEXT = CubeContext(data_dir=Path("/data"), work_dir=Path("/work"))


class _FakeCube:
    """Cube whose result or exception is fixed by the test."""

    def __init__(self, result: Any) -> None:
        """Store the result or exception returned by run."""
        self.result = result
        self.calls: list[tuple[tuple[CubeItem, ...], Mapping[str, Any], CubeContext]] = []

    @property
    def passport(self) -> CubePassport:
        """Return the fake passport."""
        return CubePassport(name="fake", work_type=WorkType.LOCAL, description="fake")

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Record the call and return or raise the scripted result."""
        self.calls.append((tuple(items), config, context))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def test_run_batch_passes_batch_and_returns_valid_result() -> None:
    """A conforming cube receives items, config and context unchanged."""
    result = CubeResult(
        outcomes=[
            CubeOutcome(key="a", status=CubeOutcomeStatus.OK, outputs={"x": 1}),
            CubeOutcome(key="b", status=CubeOutcomeStatus.REJECTED, reason="нет"),
        ]
    )
    cube = _FakeCube(result)
    config = {"k": "v"}
    items = [CubeItem(key="a", inputs={"i": 1}), CubeItem(key="b")]
    assert run_batch(cube, items, config, context=_CONTEXT) is result
    assert cube.calls == [(tuple(items), config, _CONTEXT)]


def test_run_batch_preserves_retry_and_failed_outcomes() -> None:
    """Retry and failed outcomes with reasons pass through validation."""
    result = CubeResult(
        outcomes=[
            CubeOutcome(key="a", status=CubeOutcomeStatus.RETRY, reason="сеть"),
            CubeOutcome(key="b", status=CubeOutcomeStatus.FAILED, reason="битый вход"),
        ]
    )
    cube = _FakeCube(result)
    items = [CubeItem(key="b"), CubeItem(key="a")]
    assert run_batch(cube, items, {}, context=_CONTEXT) is result


def test_empty_batch_returns_empty_without_calling_cube() -> None:
    """An empty batch never invokes the cube."""
    cube = _FakeCube(CubeTransientError("должно не вызываться"))
    assert run_batch(cube, [], {}, context=_CONTEXT).outcomes == ()
    assert cube.calls == []


def test_duplicate_input_keys_fail_before_cube_call() -> None:
    """Duplicate input keys are rejected by the executor."""
    cube = _FakeCube(CubeResult())
    items = [CubeItem(key="a"), CubeItem(key="a")]
    with pytest.raises(CubePermanentError):
        run_batch(cube, items, {}, context=_CONTEXT)
    assert cube.calls == []


def test_batch_exceptions_propagate() -> None:
    """Transient and permanent batch errors are not swallowed."""
    item = CubeItem(key="a")
    with pytest.raises(CubeTransientError):
        run_batch(_FakeCube(CubeTransientError("временно")), [item], {}, context=_CONTEXT)
    with pytest.raises(CubePermanentError):
        run_batch(_FakeCube(CubePermanentError("навсегда")), [item], {}, context=_CONTEXT)


@pytest.mark.parametrize(
    "result",
    [
        object(),
        CubeResult(outcomes=[CubeOutcome(key="a", status=CubeOutcomeStatus.OK)]),
        CubeResult(outcomes=[]),
        CubeResult(
            outcomes=[
                CubeOutcome(key="a", status=CubeOutcomeStatus.OK),
                CubeOutcome(key="a", status=CubeOutcomeStatus.OK),
            ]
        ),
        CubeResult(outcomes=[CubeOutcome(key="other", status=CubeOutcomeStatus.OK)]),
        CubeResult.model_construct(outcomes=(object(),)),
        CubeResult.model_construct(
            outcomes=(
                CubeOutcome.model_construct(
                    key="a",
                    status=CubeOutcomeStatus.FAILED,
                    outputs={},
                    reason="",
                ),
            )
        ),
        CubeResult.model_construct(
            outcomes=(
                CubeOutcome.model_construct(
                    key="a",
                    status=CubeOutcomeStatus.RETRY,
                    outputs={},
                    reason=None,
                ),
            )
        ),
    ],
)
def test_protocol_violations_are_permanent_errors(result: object) -> None:
    """Missing, duplicate, foreign or malformed outcomes are protocol errors."""
    items = [CubeItem(key="a"), CubeItem(key="b")]
    with pytest.raises(CubePermanentError):
        run_batch(_FakeCube(result), items, {}, context=_CONTEXT)  # type: ignore[arg-type]


def test_run_cube_uses_global_registry_and_local_injection() -> None:
    """Builtins resolve from the process registry and tests can inject one."""
    item = CubeItem(key="k", inputs={"template": "hi {name}", "values": {"name": "x"}})
    global_result = run_cube("prompts", [item], {}, context=_CONTEXT)
    assert global_result.outcomes[0].outputs == {"prompt": "hi x"}
    fake = _FakeCube(CubeResult(outcomes=[CubeOutcome(key="k", status=CubeOutcomeStatus.OK)]))
    local = CubeRegistry({"custom": lambda: fake})
    local_result = run_cube("custom", [CubeItem(key="k")], {}, context=_CONTEXT, registry=local)
    assert local_result.outcomes[0].key == "k"
    assert fake.calls


def test_run_cube_rejects_unknown_and_empty_names() -> None:
    """Unknown or empty cube names raise the cube registry error."""
    with pytest.raises(CubeError):
        run_cube("missing", [], {}, context=_CONTEXT)
    with pytest.raises(CubeError):
        run_cube("", [], {}, context=_CONTEXT)
