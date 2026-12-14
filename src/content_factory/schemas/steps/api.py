"""HTTP bodies of the production step endpoints."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from content_factory.schemas.steps.settings import StepMode, StepName


class StepView(BaseModel):
    """One profile and step with its effective settings and guard state."""

    model_config = ConfigDict(frozen=True)

    profile_id: str
    step: StepName
    mode: StepMode
    target: int = Field(ge=0)
    refill_at: int = Field(ge=0)
    limit: int = Field(ge=1)
    error_streak: int = Field(ge=0)
    idle_ticks: int = Field(ge=0)
    tripped_at: str | None
    trip_reason: str | None
    last_success_at: str | None


class StepsResponse(BaseModel):
    """Every profile and step known to the production API."""

    model_config = ConfigDict(frozen=True)

    steps: tuple[StepView, ...]


class StepModeRequest(BaseModel):
    """New mode and optional target of one profile and step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: StepMode
    target: int | None = Field(default=None, ge=0)


__all__ = ["StepModeRequest", "StepView", "StepsResponse"]
