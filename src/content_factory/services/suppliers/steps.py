"""Step controls of supplier recipes under the ``supplier/<id>`` owner."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.steps import get_state
from content_factory.exceptions.errors import ProfileStorageError, SupplierError
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.steps.api import StepView
from content_factory.schemas.steps.catalog import RecipeStepBinding
from content_factory.schemas.steps.settings import StepMode, require_step_id
from content_factory.schemas.suppliers.registry import (
    SupplierInfo,
    require_supplier_id,
    supplier_owner_id,
)
from content_factory.services.cubes import CubeRegistry
from content_factory.services.steps.catalog import find_supplier_binding
from content_factory.services.steps.pause import _view, reset, set_mode
from content_factory.services.suppliers.registry import get_supplier
from content_factory.utils.storage import log_storage_failure


@dataclass(frozen=True, slots=True)
class SupplierStepTarget:
    """Validated supplier and recipe step binding."""

    supplier: SupplierInfo
    binding: RecipeStepBinding

    @property
    def owner_id(self) -> str:
        """Return the queue/settings owner ``supplier/<id>``."""
        return supplier_owner_id(self.supplier.id)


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
    """Switch one supplier recipe step mode and return its effective view."""
    moment = now or datetime.now(UTC)
    resolved = supplier_step_target(data_dir, supplier_id, step, cubes=cubes)
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "сохранить", subject="настройки шага поставщика")
        raise ProfileStorageError("не удалось сохранить настройки шага") from ex
    try:
        updated = set_mode(
            connection,
            resolved.owner_id,
            resolved.binding.id,
            mode,
            config=config,
            now=moment,
            target=target,
            refill_at=refill_at,
            work_type=resolved.binding.work_type,
        )
        state = get_state(connection, resolved.owner_id, resolved.binding.id)
    except DatabaseError as ex:
        log_storage_failure(ex, "сохранить", subject="настройки шага поставщика")
        raise ProfileStorageError("не удалось сохранить настройки шага") from ex
    finally:
        connection.close()
    return _view(updated, state, resolved.owner_id)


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
    resolved = supplier_step_target(data_dir, supplier_id, step, cubes=cubes)
    try:
        connection = connect(data_dir / DB_DIR / DB_FILENAME)
    except (OSError, DatabaseError) as ex:
        log_storage_failure(ex, "сбросить", subject="настройки шага поставщика")
        raise ProfileStorageError("не удалось сбросить настройки шага") from ex
    try:
        updated = reset(
            connection,
            resolved.owner_id,
            resolved.binding.id,
            config=config,
            now=moment,
            work_type=resolved.binding.work_type,
        )
        state = get_state(connection, resolved.owner_id, resolved.binding.id)
    except DatabaseError as ex:
        log_storage_failure(ex, "сбросить", subject="настройки шага поставщика")
        raise ProfileStorageError("не удалось сбросить настройки шага") from ex
    finally:
        connection.close()
    return _view(updated, state, resolved.owner_id)


__all__ = [
    "SupplierStepTarget",
    "reset_supplier_step",
    "supplier_step_target",
    "update_supplier_step_mode",
]
