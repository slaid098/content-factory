"""Database reads of supplier refill status for the read-only supplier API.

The capsule entry owns the operational database: it joins supplier recipe
steps with their stored modes, guard state and raw-pool counters and returns
plain schemas. The view module stays free of database imports. A missing
database is not an error: reads answer effective defaults and zero counters
without creating the file, directory, WAL or migrations.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect_readonly, db_exists
from content_factory.db.errors import DatabaseError
from content_factory.db.raw_pool import count_raw_items
from content_factory.db.steps import get_settings, get_state
from content_factory.exceptions.errors import ProfileStorageError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import WorkType
from content_factory.schemas.database.port import Connection
from content_factory.schemas.steps.api import StepView
from content_factory.schemas.steps.settings import (
    EMPTY_STATE,
    StepMode,
    StepSettings,
    StepState,
    default_settings,
)
from content_factory.schemas.suppliers.api import SupplierStatus, SupplierVariantStock
from content_factory.schemas.suppliers.registry import SupplierInfo, supplier_owner_id
from content_factory.services.cubes import plan_variants
from content_factory.services.suppliers.refill import (
    available_raw_count,
    pending_item_count,
    supplier_paused,
)
from content_factory.utils.storage import log_storage_failure


def read_supplier_status(
    data_dir: Path,
    supplier: SupplierInfo,
    config: GeneratorConfig,
) -> SupplierStatus:
    """Return the refill status of one supplier with its step settings.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        supplier: Validated supplier from the registry.
        config: Global generator goal and threshold for missing step rows.

    Returns:
        The aggregate mode, per-step settings and guard state, raw-pool
        counters per variant and the latest trip reason; defaults when the
        database is missing.

    Raises:
        ProfileStorageError: The operational database cannot be read.
    """
    db_path = data_dir / DB_DIR / DB_FILENAME
    if not db_exists(db_path):
        return _default_status(supplier, config)
    return _with_connection(
        db_path,
        lambda connection: _status(connection, supplier, config),
    )


def read_supplier_statuses(
    data_dir: Path,
    suppliers: Sequence[SupplierInfo],
    config: GeneratorConfig,
) -> tuple[SupplierStatus, ...]:
    """Return refill statuses of many suppliers over one database connection.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        suppliers: Validated suppliers from the registry, in view order.
        config: Global generator goal and threshold for missing step rows.

    Returns:
        One status per supplier in the order of ``suppliers``; defaults when
        the database is missing. An empty list never opens the database.

    Raises:
        ProfileStorageError: The operational database cannot be read.
    """
    if not suppliers:
        return ()
    db_path = data_dir / DB_DIR / DB_FILENAME
    if not db_exists(db_path):
        return tuple(_default_status(supplier, config) for supplier in suppliers)
    return _with_connection(
        db_path,
        lambda connection: tuple(_status(connection, supplier, config) for supplier in suppliers),
    )


def _with_connection[Result](
    db_path: Path,
    read: Callable[[Connection], Result],
) -> Result:
    """Run one read against the existing operational database and close it.

    Raises:
        ProfileStorageError: The database cannot be opened or read.
    """
    try:
        connection = connect_readonly(db_path)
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


def _status(
    connection: Connection,
    supplier: SupplierInfo,
    config: GeneratorConfig,
) -> SupplierStatus:
    """Build the refill status of one supplier from its stored state."""
    owner = supplier_owner_id(supplier.id)
    steps, states = _step_views(connection, supplier, owner, config)
    return _status_from(
        steps=steps,
        states=states,
        variants=tuple(
            _variant_stock(connection, supplier, variant.id)
            for variant in supplier.variants.values()
        ),
        paused=supplier_paused(connection, supplier),
    )


def _default_status(supplier: SupplierInfo, config: GeneratorConfig) -> SupplierStatus:
    """Build the effective status of one supplier without a database."""
    owner = supplier_owner_id(supplier.id)
    return _status_from(
        steps=tuple(
            _step_view(
                default_settings(owner, step_id, config, work_type),
                EMPTY_STATE,
                owner,
            )
            for step_id, work_type in _bindings(supplier)
        ),
        states={},
        variants=tuple(
            SupplierVariantStock(
                variant_id=variant.id,
                type=variant.type,
                raw=0,
                claimed=0,
                pending=0,
            )
            for variant in supplier.variants.values()
        ),
        paused=False,
    )


def _status_from(
    *,
    steps: Sequence[StepView],
    states: Mapping[str, StepState],
    variants: Sequence[SupplierVariantStock],
    paused: bool,
) -> SupplierStatus:
    """Assemble one supplier status from effective settings and counters."""
    return SupplierStatus(
        mode=StepMode.MANUAL if paused else StepMode.AUTO,
        trip_reason=_trip_reason(states),
        steps=tuple(steps),
        variants=tuple(variants),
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
    for step_id, work_type in _bindings(supplier):
        state = get_state(connection, owner, step_id)
        states[step_id] = state
        steps.append(
            _step_view(
                get_settings(connection, owner, step_id, config, work_type),
                state,
                owner,
            )
        )
    return tuple(steps), states


def _bindings(supplier: SupplierInfo) -> tuple[tuple[str, WorkType], ...]:
    """Return the ordered union of step ids and work types across variants."""
    order: list[str] = []
    work_types: dict[str, WorkType] = {}
    for plan in plan_variants(tuple(supplier.variants.values())):
        for step in plan.steps:
            if step.id not in work_types:
                order.append(step.id)
                work_types[step.id] = step.work_type
    return tuple((step_id, work_types[step_id]) for step_id in order)


def _step_view(
    settings: StepSettings,
    state: StepState,
    owner: str,
) -> StepView:
    """Build the API view of one supplier step; the owner is its profile id."""
    return StepView(
        profile_id=owner,
        step=settings.step,
        mode=settings.mode,
        target=settings.target,
        refill_at=settings.refill_at,
        limit=settings.limit,
        error_streak=state.error_streak,
        idle_ticks=state.idle_ticks,
        tripped_at=state.tripped_at,
        trip_reason=state.trip_reason,
        last_success_at=state.last_success_at,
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


def _trip_reason(states: Mapping[str, StepState]) -> str | None:
    """Return the latest guard trip reason of the supplier steps, if any."""
    tripped = [state for state in states.values() if state.trip_reason is not None]
    if not tripped:
        return EMPTY_STATE.trip_reason
    latest = max(tripped, key=lambda state: state.tripped_at or "")
    return latest.trip_reason


__all__ = ["read_supplier_status", "read_supplier_statuses"]
