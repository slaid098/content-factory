"""Read-only supplier views of the generation state.

The supplier API never writes: it reads ``supplier.yaml`` directories and
answers the stored mode, goal, threshold and last error of every supplier. The
database stays in the capsule entry ``service.py``; this module only shapes
schemas. A broken supplier directory is skipped by the registry, so one bad
supplier never hides the rest.
"""

from __future__ import annotations

from pathlib import Path

from content_factory.schemas.suppliers.view import SupplierView
from content_factory.services.suppliers.registry import get_supplier, list_suppliers
from content_factory.services.suppliers.service import (
    read_supplier_view,
    read_supplier_views,
)


def list_supplier_views(data_dir: Path) -> tuple[SupplierView, ...]:
    """Return every readable supplier with its generation state.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.

    Returns:
        One view per supplier in id order; broken suppliers are skipped by the
        registry.

    Raises:
        ProfileStorageError: The operational database cannot be read.
    """
    return read_supplier_views(data_dir, list_suppliers(data_dir))


def get_supplier_view(data_dir: Path, supplier_id: str) -> SupplierView:
    """Return one supplier with its generation state.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        supplier_id: Safe supplier id ``[a-z0-9][a-z0-9_-]*``.

    Returns:
        The read-only supplier view.

    Raises:
        SupplierError: The id is unsafe, the supplier is missing or broken.
        ProfileStorageError: The operational database cannot be read.
    """
    return read_supplier_view(data_dir, get_supplier(data_dir, supplier_id))


__all__ = ["get_supplier_view", "list_supplier_views"]
