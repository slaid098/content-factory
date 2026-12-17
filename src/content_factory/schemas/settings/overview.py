"""Read-only safe overview of runtime, environment, step and check settings."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from content_factory.schemas.profiles.pipeline import (
    PipelineCheckContract,
    PipelineStageContract,
)


class SettingRow(BaseModel):
    """One read-only setting row: key, description, rendered value and source."""

    model_config = ConfigDict(frozen=True)

    key: str
    description: str
    value: str
    src: str


class SettingGroup(BaseModel):
    """One ordered read-only settings group shown as a ``details`` block."""

    model_config = ConfigDict(frozen=True)

    key: str
    title: str
    source: str
    open: bool = False
    rows: tuple[SettingRow, ...] = Field(default_factory=tuple)


class SettingsOverviewResponse(BaseModel):
    """Safe values from config.yaml, env, DB and Prefect; secrets never included."""

    model_config = ConfigDict(frozen=True, extra="allow")

    run: dict[str, Any]
    session: dict[str, Any]
    search: dict[str, Any]
    filter: dict[str, Any]
    download: dict[str, Any]
    config: dict[str, Any]
    runtime: dict[str, Any]
    generator: dict[str, Any]
    languages: dict[str, Any]
    delivery: dict[str, Any]
    device: dict[str, Any]
    safety: dict[str, Any]
    env: dict[str, Any]
    environment: dict[str, Any]
    steps: dict[str, Any]
    step_settings: dict[str, Any]
    step_defaults: dict[str, Any]
    profile_steps: list[dict[str, Any]]
    schedules: dict[str, Any]
    prefect_schedules: dict[str, Any]
    prefect: dict[str, Any]
    checks: dict[str, PipelineCheckContract]
    check_metadata: dict[str, PipelineCheckContract]
    producers: dict[str, PipelineCheckContract]
    stages: tuple[PipelineStageContract, ...]
    delivery_retention_hours: int
    device_gate_enabled: bool
    device_link_ttl_hours: int
    link_ttl_hours: int
    link_ttl_seconds: int
    device_ttl_days: int
    device_ttl_days_value: int
    rent_pool_size: int
    safety_frames: int
    safety_threshold: float
    safety_nude_threshold: float
    safety_frame_attempts: int
    comfy_job_timeout: int
    comfy_health_timeout: int
    groups: tuple[SettingGroup, ...] = ()


__all__ = ["SettingGroup", "SettingRow", "SettingsOverviewResponse"]
