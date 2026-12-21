"""HTTP bodies of the production step endpoints."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from content_factory.schemas.steps.settings import StepMode, StepName, is_safe_step_id

ITEMS_DEFAULT_LIMIT = 50
ITEMS_MAX_LIMIT = 200
JOURNAL_DEFAULT_LIMIT = 100
JOURNAL_MAX_LIMIT = 500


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


class ProductionItemView(BaseModel):
    """Read-only row of the generic production item queue."""

    model_config = ConfigDict(frozen=True)

    profile_id: str
    variant_id: str
    item_key: str
    step_id: str
    status: str
    inputs: dict[str, Any] = Field(default_factory=dict)
    outputs: dict[str, Any] = Field(default_factory=dict)
    state: dict[str, Any] = Field(default_factory=dict)
    reason: str | None = None
    error: str | None = None
    created_at: str
    updated_at: str


class ProductionItemsResponse(BaseModel):
    """Newest rows of the production item queue of one profile."""

    model_config = ConfigDict(frozen=True)

    profile_id: str
    items: tuple[ProductionItemView, ...]


class ProductionJournalEntryView(BaseModel):
    """Read-only event of the production item journal."""

    model_config = ConfigDict(frozen=True)

    event_id: str
    profile_id: str
    variant_id: str
    item_key: str
    step_id: str
    event: str
    reason: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class ProductionJournalResponse(BaseModel):
    """Newest journal events of one profile."""

    model_config = ConfigDict(frozen=True)

    profile_id: str
    entries: tuple[ProductionJournalEntryView, ...]


__all__ = [
    "ITEMS_DEFAULT_LIMIT",
    "ITEMS_MAX_LIMIT",
    "JOURNAL_DEFAULT_LIMIT",
    "JOURNAL_MAX_LIMIT",
    "ProductionItemView",
    "ProductionItemsResponse",
    "ProductionJournalEntryView",
    "ProductionJournalResponse",
    "StepModeRequest",
    "StepRunResponse",
    "StepView",
    "StepsResponse",
]
