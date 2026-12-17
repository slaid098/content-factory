"""Metadata contracts of pipeline stages and checks."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from content_factory.schemas.steps.settings import StepMode


class PipelineCheckContract(BaseModel):
    """Stable metadata of one check or gate of a profile pipeline.

    The common fields are typed for clients, while implementation details
    such as questions, floors or frame points stay available as extra fields
    without a second Python list: their values come from the check module.
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    id: str
    name: str
    description: str = ""
    kind: str = "check"
    stage: str = ""
    engine: str | None = None
    implementation: str | None = None
    function: str | None = None
    aliases: tuple[str, ...] = ()
    flow: str | None = None
    producer: str | None = None
    producers: tuple[str, ...] = ()
    mode: StepMode | None = None
    schedule: str | None = None
    cron: str | None = None
    tick: str | None = None
    active: bool | None = None
    schedule_active: bool | None = None
    schedule_status: str = "unknown"
    prefect_deployment: str | None = None
    source: str | None = None
    rules: tuple[str, ...] = ()
    thresholds: dict[str, Any] = Field(default_factory=dict)
    prompts: tuple[str, ...] = ()
    prompt_links: tuple[str, ...] = ()
    rubric: str | None = None
    rubric_links: tuple[str, ...] = ()
    vision: bool = False
    vision_checks: bool | None = None
    threshold: float | None = None
    nude_threshold: float | None = None
    questions: dict[str, str] = Field(default_factory=dict)
    question_ids: tuple[str, ...] = ()
    frames: int | None = None
    frame_count: int | None = None
    frame_points: dict[str, Any] = Field(default_factory=dict)
    frame_range: dict[str, Any] = Field(default_factory=dict)
    frame_ratios: tuple[float, ...] = ()
    last_frame: bool | None = None
    preflight: bool | None = None
    attempts: int | None = None
    timeout_seconds: float | None = None
    model: str | None = None
    temperature: float | None = None
    criteria: tuple[str, ...] = ()
    floors: dict[str, int] = Field(default_factory=dict)
    pass_score: int | None = None
    min_bytes: int | None = None
    min_kib: int | None = None
    require_video: bool | None = None
    require_audio: str | None = None
    exact_size: bool | None = None
    jpeg: bool | None = None
    non_empty: bool | None = None
    duration_tolerance: dict[str, Any] = Field(default_factory=dict)
    min_length: int | None = None
    max_length: int | None = None
    min_chars: int | None = None
    max_chars: int | None = None
    min_words: int | None = None
    max_words: int | None = None
    sidecar: bool | None = None
    format: str | None = None
    outputs: tuple[str, ...] = ()
    lease_seconds: int | None = None
    queue_limit: int | None = None
    queue_lease: dict[str, Any] = Field(default_factory=dict)
    step_guard: dict[str, Any] = Field(default_factory=dict)
    subchecks: tuple[dict[str, Any], ...] = ()
    result_contract: bool | None = None
    artifact_hash: bool | None = None
    ffprobe: bool | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    prompt: str | None = None
    source_location: str | None = None


class PipelineCheckLine(BaseModel):
    """Display line of one stage check: short name and full description."""

    model_config = ConfigDict(frozen=True)

    name: str
    description: str = ""


class PipelineStageContract(BaseModel):
    """Stable metadata of one ordered stage of a profile pipeline."""

    model_config = ConfigDict(frozen=True, extra="allow")

    id: str
    block: str
    step: str | None = None
    name: str
    description: str = ""
    kind: str = "stage"
    producer: str | None = None
    producers: tuple[str, ...] = ()
    flow: str | None = None
    producer_flow: str | None = None
    flows: tuple[str, ...] = ()
    engine: str | None = None
    mode: StepMode | None = None
    default_mode: StepMode | None = None
    schedule: str | None = None
    cron: str | None = None
    timezone: str | None = None
    schedule_active: bool | None = None
    active: bool | None = None
    tick: str | None = None
    schedule_status: str = "unknown"
    prefect_deployment: str | None = None
    entrypoint: str | None = None
    rules: tuple[str, ...] = ()
    thresholds: dict[str, Any] = Field(default_factory=dict)
    prompts: tuple[str, ...] = ()
    prompt_links: tuple[str, ...] = ()
    rubric_links: tuple[str, ...] = ()
    settings: dict[str, Any] = Field(default_factory=dict)
    producer_metadata: PipelineCheckContract | None = None
    checks: tuple[PipelineCheckContract, ...] = ()
    flow_label: str | None = None
    subtitle: str = ""
    display_checks: tuple[PipelineCheckLine, ...] = ()

    @model_validator(mode="after")
    def _fill_display_copy(self) -> PipelineStageContract:
        """Fill additive display copy from the contract fields when absent."""
        if self.flow_label is None:
            object.__setattr__(
                self,
                "flow_label",
                self.flow or self.producer_flow or self.block,
            )
        if not self.subtitle:
            object.__setattr__(self, "subtitle", self.description)
        if not self.display_checks:
            lines = tuple(
                PipelineCheckLine(
                    name=check.name or check.id,
                    description=check.description or "; ".join(check.rules),
                )
                for check in self.checks
            )
            object.__setattr__(self, "display_checks", lines)
        return self


__all__ = ["PipelineCheckContract", "PipelineCheckLine", "PipelineStageContract"]
