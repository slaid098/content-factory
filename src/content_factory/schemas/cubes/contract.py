"""Contract of the cube batch executor.

A cube is a named unit that transforms a batch of items. Its passport states
what work it performs, and its run method returns one outcome per input key.
These immutable models are shared by the cube registry, the pure cubes and the
services that execute batches.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator


class WorkType(StrEnum):
    """Kind of work a cube performs in a pipeline step."""

    GENERATE = "generate"
    LLM = "llm"
    LOCAL = "local"


class CubePassport(BaseModel):
    """Identity and declared work type of one cube."""

    model_config = ConfigDict(frozen=True)

    name: str
    work_type: WorkType
    description: str


class CubeItem(BaseModel):
    """One input item of a cube batch.

    ``state`` is the durable per-item checkpoint carried from the queue row;
    cubes read and update it through the optional state port of the context.
    """

    model_config = ConfigDict(frozen=True)

    key: str
    inputs: Mapping[str, Any] = Field(default_factory=dict)
    state: Mapping[str, Any] = Field(default_factory=dict)


class CubeOutcomeStatus(StrEnum):
    """Verdict of a cube on one input item."""

    OK = "ok"
    REJECTED = "rejected"
    RETRY = "retry"
    FAILED = "failed"


class CubeOutcome(BaseModel):
    """Result of one item: outputs on success, a reason on any other verdict."""

    model_config = ConfigDict(frozen=True)

    key: str
    status: CubeOutcomeStatus
    outputs: Mapping[str, Any] = Field(default_factory=dict)
    reason: str | None = None

    @model_validator(mode="after")
    def _require_reason(self) -> CubeOutcome:
        """Reject a non-ok outcome that carries no non-empty reason."""
        if self.status is not CubeOutcomeStatus.OK and (
            self.reason is None or not self.reason.strip()
        ):
            raise ValueError(f"исход {self.status.value} для {self.key!r} без причины")
        return self


class CubeResult(BaseModel):
    """Outcomes of a whole cube batch."""

    model_config = ConfigDict(frozen=True)

    outcomes: tuple[CubeOutcome, ...] = ()


class CubeContext(BaseModel):
    """Execution context available to a cube batch.

    ``state`` is an optional durable item-state port and ``servers`` an
    optional per-pass server tracker; both stay ``None`` outside the GPU
    worker so pure cubes and tests keep the plain directory contract.
    """

    model_config = ConfigDict(frozen=True)

    data_dir: Path
    work_dir: Path
    state: Any = None
    servers: Any = None
    owner_id: str | None = None
    variant_id: str | None = None
    step_id: str | None = None
    content_type: str | None = None


class Cube(Protocol):
    """Port of a cube that executes a batch of items."""

    @property
    def passport(self) -> CubePassport:
        """Passport with the cube name, work type and description."""
        ...

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Process *items* with *config* and return one outcome per key."""
        ...
