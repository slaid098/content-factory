"""HTTP bodies of the read-only supplier card."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class SupplierView(BaseModel):
    """One read-only supplier of the runtime data directory."""

    model_config = ConfigDict(frozen=True)

    id: str
    description: str | None = None


class SuppliersResponse(BaseModel):
    """Every readable supplier of the runtime data directory."""

    model_config = ConfigDict(frozen=True)

    suppliers: tuple[SupplierView, ...]


__all__ = ["SupplierView", "SuppliersResponse"]
