"""Validated configuration DTO of the universal LLM cube."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class _SchemaFieldSpec(BaseModel):
    """One field rule of a declarative JSON-object schema."""

    model_config = ConfigDict(frozen=True)

    type: Literal["string", "number", "integer", "boolean", "array", "object"]
    required: bool = True
    min: float | None = None
    max: float | None = None
    enum: tuple[Any, ...] | None = None


class _SchemaSpec(BaseModel):
    """Declarative JSON-object schema of the model answer."""

    model_config = ConfigDict(frozen=True)

    fields: Mapping[str, _SchemaFieldSpec]


class _VerdictScoreSpec(BaseModel):
    """One score rule of the judge verdict."""

    model_config = ConfigDict(frozen=True)

    max: float
    floor: float | None = None


class _VerdictRules(BaseModel):
    """Score rules and passing threshold of the judge verdict."""

    model_config = ConfigDict(frozen=True)

    scores: Mapping[str, _VerdictScoreSpec]
    pass_score: float


class _BatchSpec(BaseModel):
    """Size of one batched model request."""

    model_config = ConfigDict(frozen=True)

    size: int = 10


class LlmCubeConfig(BaseModel):
    """Role, templates, image input, schema, batch and verdict rules."""

    model_config = ConfigDict(frozen=True)

    role: str
    model: str | None
    temperature: float
    system: str | None
    prompt: str | None
    image_input: str | None
    schema_spec: _SchemaSpec | None = None
    verdict: _VerdictRules | None = None
    batch: _BatchSpec | None = None
