"""HTTP bodies of the production step endpoints."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from content_factory.schemas.steps.settings import StepMode, StepName, is_safe_step_id


class StepView(BaseModel):
    """One profile and step with its effective settings and guard state."""

    model_config = ConfigDict(frozen=True)

    profile_id: str
    step: StepName | str
    mode: StepMode
    target: int = Field(ge=0)
    refill_at: int = Field(ge=0)
    limit: int = Field(ge=1)
    error_streak: int = Field(ge=0)
    idle_ticks: int = Field(ge=0)
    tripped_at: str | None
    trip_reason: str | None
    last_success_at: str | None

    @field_validator("step")
    @classmethod
    def _validate_step(cls, value: StepName | str) -> StepName | str:
        """Reject a malformed dynamic step id in a response model."""
        if not is_safe_step_id(value):
            raise ValueError(f"недопустимый id шага: {value!r}")
        return value


class StepsResponse(BaseModel):
    """Every profile and step known to the production API."""

    model_config = ConfigDict(frozen=True)

    steps: tuple[StepView, ...]


class StepModeRequest(BaseModel):
    """New mode and optional target of one profile and step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: StepMode
    target: int | None = Field(default=None, ge=0)


class StepRunResponse(BaseModel):
    """Accepted manual run request of one recipe step."""

    model_config = ConfigDict(frozen=True)

    profile_id: str
    step: str
    status: Literal["started"] = "started"
    flow_run_id: str | None = None


__all__ = ["StepModeRequest", "StepRunResponse", "StepView", "StepsResponse"]
