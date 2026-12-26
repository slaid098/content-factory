"""HTTP bodies of the read-only supplier endpoints."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.cubes.contract import WorkType
from content_factory.schemas.steps.api import StepView
from content_factory.schemas.steps.settings import StepMode


class SupplierRecipeStep(BaseModel):
    """One cube step of a supplier recipe variant with its declared config.

    ``config`` keeps the prompts, rules and thresholds exactly as the recipe
    declares them, so the list shows what the supplier runs without a write
    API.
    """

    model_config = ConfigDict(frozen=True)

    id: str
    cube: str
    work_type: WorkType
    config: dict[str, Any] = Field(default_factory=dict)


class SupplierRecipeVariant(BaseModel):
    """One named supplier variant with its ordered steps."""

    model_config = ConfigDict(frozen=True)

    id: str
    type: ContentType
    steps: tuple[SupplierRecipeStep, ...]


class SupplierVariantStock(BaseModel):
    """Raw-pool counters of one supplier variant."""

    model_config = ConfigDict(frozen=True)

    variant_id: str
    type: ContentType
    raw: int = Field(ge=0)
    claimed: int = Field(ge=0)
    pending: int = Field(ge=0)


class SupplierStatus(BaseModel):
    """Refill state of one supplier: mode, steps, counters and last trip.

    ``mode`` is ``manual`` when any supplier step has an explicitly stored
    ``manual`` row, because that is exactly what pauses the refill. The
    per-step ``steps`` list keeps the effective settings, including defaults
    of steps without a stored row.
    """

    model_config = ConfigDict(frozen=True)

    mode: StepMode
    trip_reason: str | None = None
    steps: tuple[StepView, ...]
    variants: tuple[SupplierVariantStock, ...]


class SupplierView(BaseModel):
    """One read-only supplier with its variants, prompts and refill status."""

    model_config = ConfigDict(frozen=True)

    id: str
    description: str | None = None
    target: int = Field(ge=1)
    refill_at: int = Field(ge=0)
    variants: tuple[SupplierRecipeVariant, ...]
    status: SupplierStatus


class SuppliersResponse(BaseModel):
    """Every readable supplier of the runtime data directory."""

    model_config = ConfigDict(frozen=True)

    suppliers: tuple[SupplierView, ...]


__all__ = [
    "SupplierRecipeStep",
    "SupplierRecipeVariant",
    "SupplierStatus",
    "SupplierVariantStock",
    "SupplierView",
    "SuppliersResponse",
]
