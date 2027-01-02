"""Read-only supplier generation endpoints."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, status
from loguru import logger

from content_factory.api.v1.routes.content import require_delivery_token
from content_factory.config.settings import Settings
from content_factory.exceptions.errors import ProfileStorageError, SupplierError
from content_factory.schemas.suppliers.registry import require_supplier_id
from content_factory.schemas.suppliers.view import SuppliersResponse, SupplierView
from content_factory.services.suppliers import get_supplier_view, list_supplier_views
from content_factory.utils.storage import log_storage_failure

suppliers_router = APIRouter()

_AUTH_RESPONSES: dict[int | str, dict[str, str]] = {
    status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid token"},
    status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Delivery is disabled"},
}


@suppliers_router.get(
    "/production/suppliers",
    response_model=SuppliersResponse,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "Suppliers cannot be read"},
    },
)
def list_suppliers_index(
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> SuppliersResponse:
    """Return every supplier with its mode, goal, threshold and last error."""
    try:
        return SuppliersResponse(suppliers=list_supplier_views(settings.data_dir))
    except ProfileStorageError as ex:
        log_storage_failure(ex, "прочитать", subject="поставщики")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="suppliers unavailable",
        ) from ex


@suppliers_router.get(
    "/production/suppliers/{supplier_id}",
    response_model=SupplierView,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": "Unsafe supplier id, missing or broken supplier"
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The supplier cannot be read"},
    },
)
def get_supplier_detail(
    supplier_id: Annotated[str, Path(min_length=1, max_length=100)],
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> SupplierView:
    """Return one supplier with its mode, goal, threshold and last error."""
    sid = _supplier_id(supplier_id)
    try:
        return get_supplier_view(settings.data_dir, sid)
    except SupplierError as ex:
        logger.bind(supplier=sid, error=ex, error_type=type(ex).__name__).warning(
            "Поставщик недоступен"
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="supplier not found",
        ) from ex
    except ProfileStorageError as ex:
        log_storage_failure(ex, "прочитать", subject="поставщик")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="supplier unavailable",
        ) from ex


def _supplier_id(supplier_id: str) -> str:
    """Validate a supplier path segment and return its safe id."""
    try:
        return require_supplier_id(supplier_id)
    except SupplierError as ex:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="unsafe supplier id",
        ) from ex


__all__ = ["suppliers_router"]
