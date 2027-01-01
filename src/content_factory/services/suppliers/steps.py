"""Step controls of supplier recipes under the ``supplier/<id>`` owner."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.steps import get_state
from content_factory.exceptions.errors import ProfileStorageError, SupplierError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.cubes.contract import WorkType
from content_factory.schemas.steps.api import StepView
from content_factory.schemas.steps.settings import SESSION_STEP, StepMode, require_step_id
from content_factory.schemas.suppliers.registry import (
    SupplierStepTarget,
    require_supplier_id,
    supplier_owner_id,
)
from content_factory.services.cubes import CubeRegistry
from content_factory.services.steps.catalog import find_supplier_binding
from content_factory.services.steps.pause import _view, reset, set_mode
from content_factory.services.suppliers.registry import get_supplier
from content_factory.utils.storage import log_storage_failure


def supplier_step_target(
    data_dir: Path,
    supplier_id: str,
    step: str,
    *,
    cubes: CubeRegistry | None = None,
) -> SupplierStepTarget:
    """Validate a supplier id, load it and resolve one declared recipe step.

    Raises:
        SupplierError: The supplier id is unsafe, the supplier is missing or
            broken, or the step is not declared by its recipe.
        ValueError: The step id is unsafe.
    """
    sid = require_supplier_id(supplier_id)
    step_id = require_step_id(step)
    supplier = get_supplier(data_dir, sid, cubes=cubes)
    binding = find_supplier_binding(supplier, step_id, cubes=cubes)
    if binding is None:
        raise SupplierError(f"шаг {step_id!r} не входит в рецепт поставщика {sid}")
    return SupplierStepTarget(supplier=supplier, binding=binding)


def update_supplier_step_mode(
    data_dir: Path,
    supplier_id: str,
    step: str,
    mode: StepMode,
    *,
    config: GeneratorConfig,
    target: int | None = None,
    refill_at: int | None = None,
    now: datetime | None = None,
    cubes: CubeRegistry | None = None,
) -> StepView:
    """Switch one supplier recipe or session step mode and return its view."""
    moment = now or datetime.now(UTC)
    owner, step_id, work_type = _supplier_step_context(data_dir, supplier_id, step, cubes=cubes)
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "сохранить", subject="настройки шага поставщика")
        raise ProfileStorageError("не удалось сохранить настройки шага") from ex
    try:
        updated = set_mode(
            connection,
            owner,
            step_id,
            mode,
            config=config,
            now=moment,
            target=target,
            refill_at=refill_at,
            work_type=work_type,
        )
        state = get_state(connection, owner, step_id)
    except DatabaseError as ex:
        log_storage_failure(ex, "сохранить", subject="настройки шага поставщика")
        raise ProfileStorageError("не удалось сохранить настройки шага") from ex
    finally:
        connection.close()
    return _view(updated, state, owner)


def reset_supplier_step(
    data_dir: Path,
    supplier_id: str,
    step: str,
    *,
    config: GeneratorConfig,
    now: datetime | None = None,
    cubes: CubeRegistry | None = None,
) -> StepView:
    """Clear the guard and restore the default mode of one supplier step."""
    moment = now or datetime.now(UTC)
    owner, step_id, work_type = _supplier_step_context(data_dir, supplier_id, step, cubes=cubes)
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "сбросить", subject="настройки шага поставщика")
        raise ProfileStorageError("не удалось сбросить настройки шага") from ex
    try:
        updated = reset(
            connection,
            owner,
            step_id,
            config=config,
            now=moment,
            work_type=work_type,
        )
        state = get_state(connection, owner, step_id)
    except DatabaseError as ex:
        log_storage_failure(ex, "сбросить", subject="настройки шага поставщика")
        raise ProfileStorageError("не удалось сбросить настройки шага") from ex
    finally:
        connection.close()
    return _view(updated, state, owner)


def _supplier_step_context(
    data_dir: Path,
    supplier_id: str,
    step: str,
    *,
    cubes: CubeRegistry | None,
) -> tuple[str, str, WorkType]:
    """Resolve owner, step id and default work type of a supplier step.

    The session step is not part of the variant recipe: it controls the manual
    run deployment, starts paused and uses the generate work type only for its
    default limit and mode.
    """
    sid = require_supplier_id(supplier_id)
    step_id = require_step_id(step)
    if step_id == SESSION_STEP:
        supplier = get_supplier(data_dir, sid, cubes=cubes)
        return supplier_owner_id(supplier.id), SESSION_STEP, WorkType.GENERATE
    resolved = supplier_step_target(data_dir, sid, step_id, cubes=cubes)
    return resolved.owner_id, resolved.binding.id, resolved.binding.work_type


__all__ = [
    "reset_supplier_step",
    "supplier_step_target",
    "update_supplier_step_mode",
]
