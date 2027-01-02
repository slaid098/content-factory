"""HTTP bodies of the read-only supplier endpoints."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from content_factory.schemas.generation.supplier_state import SupplierMode


class SupplierView(BaseModel):
    """Generation state of one supplier: mode, goal, threshold and last error."""

    model_config = ConfigDict(frozen=True)

    id: str
    description: str | None = None
    mode: SupplierMode
    target: int = Field(ge=0)
    threshold: int = Field(ge=0)
    pause_reason: str | None = None
    last_error: str | None = None


class SuppliersResponse(BaseModel):
    """Every readable supplier of the runtime data directory."""

    model_config = ConfigDict(frozen=True)

    suppliers: tuple[SupplierView, ...]


__all__ = ["SupplierView", "SuppliersResponse"]
