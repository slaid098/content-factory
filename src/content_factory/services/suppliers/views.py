"""Read-only supplier views: recipe variants, prompts and refill status.

The supplier API never writes: it reads ``supplier.yaml`` directories and
joins every variant with its refill status. The database stays in the capsule
entry ``service.py``; this module only shapes schemas. A broken supplier
directory is skipped by the registry, so one bad recipe never hides the rest.
"""

from __future__ import annotations

from pathlib import Path

from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.suppliers.api import (
    SupplierRecipeStep,
    SupplierRecipeVariant,
    SupplierStatus,
    SupplierView,
)
from content_factory.schemas.suppliers.registry import SupplierInfo
from content_factory.services.cubes import plan_variants
from content_factory.services.suppliers.registry import get_supplier, list_suppliers
from content_factory.services.suppliers.service import (
    read_supplier_status,
    read_supplier_statuses,
)


def list_supplier_views(
    data_dir: Path,
    config: GeneratorConfig,
) -> tuple[SupplierView, ...]:
    """Return every readable supplier with its variants and refill status.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        config: Global generator goal and threshold for missing step rows.

    Returns:
        One view per supplier in id order; broken suppliers are skipped by the
        registry.

    Raises:
        ProfileStorageError: The operational database cannot be read.
    """
    suppliers = list_suppliers(data_dir)
    statuses = read_supplier_statuses(data_dir, suppliers, config)
    return tuple(
        _view(supplier, status) for supplier, status in zip(suppliers, statuses, strict=True)
    )


def get_supplier_view(
    data_dir: Path,
    supplier_id: str,
    config: GeneratorConfig,
) -> SupplierView:
    """Return one supplier with its variants and refill status.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        supplier_id: Safe supplier id ``[a-z0-9][a-z0-9_-]*``.
        config: Global generator goal and threshold for missing step rows.

    Returns:
        The read-only supplier view.

    Raises:
        SupplierError: The id is unsafe, the supplier is missing or broken.
        ProfileStorageError: The operational database cannot be read.
    """
    supplier = get_supplier(data_dir, supplier_id)
    return _view(supplier, read_supplier_status(data_dir, supplier, config))


def _view(supplier: SupplierInfo, status: SupplierStatus) -> SupplierView:
    """Build the API view of one supplier from its recipe and refill status."""
    return SupplierView(
        id=supplier.id,
        description=supplier.description,
        target=supplier.target,
        refill_at=supplier.refill_at,
        variants=_variants(supplier),
        status=status,
    )


def _variants(supplier: SupplierInfo) -> tuple[SupplierRecipeVariant, ...]:
    """Return variant plans with resolved step configs in declaration order."""
    plans = plan_variants(tuple(supplier.variants.values()))
    return tuple(
        SupplierRecipeVariant(
            id=plan.variant_id,
            type=plan.type,
            steps=tuple(
                SupplierRecipeStep(
                    id=step.id,
                    cube=step.cube,
                    work_type=step.work_type,
                    config=dict(step.config),
                )
                for step in plan.steps
            ),
        )
        for plan in plans
    )


__all__ = ["get_supplier_view", "list_supplier_views"]
