"""Read-only supplier views.

The supplier API never writes: it reads ``supplier.yaml`` directories and
shapes the card. The generation fields belong to the generator and are not
part of this view.
"""

from __future__ import annotations

from pathlib import Path

from content_factory.schemas.suppliers.registry import SupplierInfo
from content_factory.schemas.suppliers.view import SupplierView
from content_factory.services.suppliers.registry import get_supplier, list_suppliers


def list_supplier_views(data_dir: Path) -> tuple[SupplierView, ...]:
    """Return every readable supplier in id order.

    Broken suppliers are skipped by the registry, so one bad directory never
    hides the rest.
    """
    return tuple(_view(supplier) for supplier in list_suppliers(data_dir))


def get_supplier_view(data_dir: Path, supplier_id: str) -> SupplierView:
    """Return one supplier.

    Raises:
        SupplierError: The id is unsafe, the supplier is missing or broken.
    """
    return _view(get_supplier(data_dir, supplier_id))


def _view(supplier: SupplierInfo) -> SupplierView:
    """Build the read-only card of one supplier."""
    return SupplierView(id=supplier.id, description=supplier.description)


__all__ = ["get_supplier_view", "list_supplier_views"]
