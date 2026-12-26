"""Read-only supplier views: recipe variants, prompts and refill status.

The supplier API never writes: it lists ``supplier.yaml`` directories and
joins each variant with its stored step modes, guard state and raw-pool
counters. A broken supplier directory is skipped by the registry, so one bad
recipe never hides the rest.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.raw_pool import count_raw_items
from content_factory.db.steps import get_settings, get_state
from content_factory.exceptions.errors import ProfileStorageError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.database.port import Connection
from content_factory.schemas.steps.api import StepView
from content_factory.schemas.steps.settings import EMPTY_STATE, StepMode, StepState
from content_factory.schemas.suppliers.api import (
    SupplierRecipeStep,
    SupplierRecipeVariant,
    SupplierStatus,
    SupplierVariantStock,
    SupplierView,
)
from content_factory.schemas.suppliers.registry import SupplierInfo, supplier_owner_id
from content_factory.services.cubes import plan_variants
from content_factory.services.steps.catalog import supplier_step_bindings
from content_factory.services.steps.pause import _view
from content_factory.services.suppliers.refill import (
    available_raw_count,
    pending_item_count,
    supplier_paused,
)
from content_factory.services.suppliers.registry import get_supplier, list_suppliers
from content_factory.utils.storage import log_storage_failure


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
    return _with_connection(
        data_dir,
        lambda connection: tuple(
            _supplier_view(connection, supplier, config) for supplier in list_suppliers(data_dir)
        ),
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
    return _with_connection(
        data_dir,
        lambda connection: _supplier_view(connection, supplier, config),
    )


def _with_connection[Result](
    data_dir: Path,
    read: Callable[[Connection], Result],
) -> Result:
    """Run one read against the operational database and close the connection.

    Raises:
        ProfileStorageError: The database cannot be opened or read.
    """
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "прочитать", subject="поставщики")
        raise ProfileStorageError("не удалось прочитать поставщиков") from ex
    try:
        return read(connection)
    except DatabaseError as ex:
        log_storage_failure(ex, "прочитать", subject="поставщики")
        raise ProfileStorageError("не удалось прочитать поставщиков") from ex
    finally:
        connection.close()


def _supplier_view(
    connection: Connection,
    supplier: SupplierInfo,
    config: GeneratorConfig,
) -> SupplierView:
    """Build the API view of one supplier from its recipe and stored state."""
    owner = supplier_owner_id(supplier.id)
    steps, states = _step_views(connection, supplier, owner, config)
    return SupplierView(
        id=supplier.id,
        description=supplier.description,
        target=supplier.target,
        refill_at=supplier.refill_at,
        variants=_variants(supplier),
        status=SupplierStatus(
            mode=StepMode.MANUAL if supplier_paused(connection, supplier) else StepMode.AUTO,
            trip_reason=_trip_reason(states),
            steps=steps,
            variants=tuple(
                _variant_stock(connection, supplier, variant.id)
                for variant in supplier.variants.values()
            ),
        ),
    )


def _step_views(
    connection: Connection,
    supplier: SupplierInfo,
    owner: str,
    config: GeneratorConfig,
) -> tuple[tuple[StepView, ...], dict[str, StepState]]:
    """Return effective step settings and guard states of every supplier step."""
    steps: list[StepView] = []
    states: dict[str, StepState] = {}
    for binding in supplier_step_bindings(supplier):
        state = get_state(connection, owner, binding.id)
        states[binding.id] = state
        steps.append(
            _view(
                get_settings(connection, owner, binding.id, config, binding.work_type),
                state,
                owner,
            )
        )
    return tuple(steps), states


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


def _variant_stock(
    connection: Connection,
    supplier: SupplierInfo,
    variant_id: str,
) -> SupplierVariantStock:
    """Count unclaimed, claimed and pending raw items of one variant."""
    available = available_raw_count(connection, supplier.id, variant_id)
    total = count_raw_items(
        connection,
        supplier_id=supplier.id,
        supplier_variant_id=variant_id,
    )
    return SupplierVariantStock(
        variant_id=variant_id,
        type=supplier.variants[variant_id].type,
        raw=available,
        claimed=total - available,
        pending=pending_item_count(
            connection,
            supplier_owner_id(supplier.id),
            variant_id,
        ),
    )


def _trip_reason(states: dict[str, StepState]) -> str | None:
    """Return the latest guard trip reason of the supplier steps, if any."""
    tripped = [state for state in states.values() if state.trip_reason is not None]
    if not tripped:
        return EMPTY_STATE.trip_reason
    latest = max(tripped, key=lambda state: state.tripped_at or "")
    return latest.trip_reason


__all__ = ["get_supplier_view", "list_supplier_views"]
