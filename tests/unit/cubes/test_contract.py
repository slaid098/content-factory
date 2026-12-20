"""Contract validation of the cube schemas."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)


def test_work_type_values() -> None:
    """Work types cover generation, LLM and local cubes."""
    assert [item.value for item in WorkType] == ["generate", "llm", "local"]


def test_passport_and_item_are_frozen() -> None:
    """Passport and item reject field assignment."""
    passport = CubePassport(name="prompts", work_type=WorkType.LOCAL, description="d")
    item = CubeItem(key="a", inputs={"template": "x"})
    assert passport.work_type is WorkType.LOCAL
    assert dict(item.inputs) == {"template": "x"}
    with pytest.raises(ValidationError):
        passport.name = "other"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        item.key = "b"  # type: ignore[misc]


def test_outcome_requires_reason_unless_ok() -> None:
    """Every non-ok outcome carries a non-empty reason."""
    ok = CubeOutcome(key="a", status=CubeOutcomeStatus.OK, outputs={"prompt": "p"})
    assert ok.reason is None
    with pytest.raises(ValidationError):
        CubeOutcome(key="a", status=CubeOutcomeStatus.FAILED)
    with pytest.raises(ValidationError):
        CubeOutcome(key="a", status=CubeOutcomeStatus.RETRY, reason="   ")
    rejected = CubeOutcome(key="a", status=CubeOutcomeStatus.REJECTED, reason="bad")
    assert rejected.reason == "bad"


def test_result_and_context_defaults() -> None:
    """A result defaults to an empty tuple and context holds both directories."""
    assert CubeResult().outcomes == ()
    result = CubeResult(outcomes=[CubeOutcome(key="a", status=CubeOutcomeStatus.OK)])
    assert isinstance(result.outcomes, tuple)
    context = CubeContext(data_dir=Path("/data"), work_dir=Path("/work"))
    assert context.data_dir == Path("/data")
    assert context.work_dir == Path("/work")
    with pytest.raises(ValidationError):
        context.work_dir = Path("/other")  # type: ignore[misc]
