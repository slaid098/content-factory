"""Manual start of one recipe or supplier step through its tick deployment."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from loguru import logger

from content_factory.exceptions.errors import StepRunError, SupplierError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.cubes.contract import WorkType
from content_factory.schemas.steps.api import StepRunResponse
from content_factory.schemas.steps.settings import SESSION_STEP, StepName, require_step_id
from content_factory.schemas.suppliers.registry import (
    require_supplier_id,
    supplier_owner_id,
)
from content_factory.services.profiles import get_profile
from content_factory.services.steps.catalog import (
    find_binding,
    profile_step_bindings,
    supplier_step_bindings,
)
from content_factory.services.suppliers import get_supplier
from content_factory.services.suppliers.session import SESSION_DEPLOYMENT

_TICK_DEPLOYMENTS: Mapping[WorkType, str] = {
    WorkType.LLM: "llm_tick/llm_tick",
    WorkType.LOCAL: "local_tick/local_tick",
    WorkType.GENERATE: "generate_tick/generate_tick",
}


def require_single_owner_filter(profile: str | None, supplier: str | None) -> None:
    """Reject mutually exclusive profile and supplier tick filters."""
    if profile is not None and supplier is not None:
        raise ValueError("фильтры profile и supplier взаимоисключающие")


def run_step(
    data_dir: Path,
    profile_id: str,
    step: str | StepName,
    *,
    supplier: str | None = None,
    starter: Callable[..., Any],
) -> StepRunResponse:
    """Start one recipe or supplier step manually through its tick deployment.

    The deployment is chosen by the cube work type of the step: ``llm``,
    ``local`` or ``generate``. The run is started with ``scheduled_tick=False``
    and filters for one profile/supplier and step, so it executes even when the
    step is in ``manual`` mode and does not touch the guard. Existing flow runs
    are never cancelled or deleted.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profile_id: Profile identifier such as ``dating/profile_1``; ignored
            in supplier mode.
        step: Recipe step id.
        supplier: Optional safe supplier id for supplier steps.
        starter: Deployment starter with the signature of
            ``prefect.deployments.run_deployment``.

    Returns:
        Accepted run descriptor with the created flow run id when available.

    Raises:
        ValueError: The step id is empty, unsafe or too long.
        SupplierError: The supplier is missing or has no matching step.
        ProfileError: The profile is missing, has no recipe, or the step is
            not a recipe step of the profile.
        StepRunError: The deployment starter failed.
    """
    step_id = require_step_id(step)
    if supplier is not None:
        return _run_supplier_step(
            data_dir,
            supplier,
            step_id,
            starter=starter,
        )
    profile = get_profile(data_dir, profile_id)
    bindings = profile_step_bindings(profile)
    binding = find_binding(bindings, step_id)
    if binding is None:
        raise ProfileError(f"шаг {step_id!r} не входит в рецепт профиля {profile_id}")
    deployment = _TICK_DEPLOYMENTS.get(binding.work_type)
    if deployment is None:
        raise ProfileError(f"для шага {step_id!r} нет deployment тика")
    parameters = {
        "scheduled_tick": False,
        "profile": profile.id,
        "step": binding.id,
    }
    try:
        result = starter(deployment, parameters=parameters, timeout=0)
    except Exception as ex:
        logger.bind(
            profile_id=profile.id,
            step=binding.id,
            deployment=deployment,
            error=ex,
            error_type=type(ex).__name__,
        ).error("Не удалось запустить ручной тик шага {} профиля {}", binding.id, profile.id)
        raise StepRunError("step run unavailable") from ex
    return StepRunResponse(
        profile_id=profile.public_id,
        step=binding.id,
        flow_run_id=_flow_run_id(result),
    )


def _run_supplier_step(
    data_dir: Path,
    supplier: str,
    step_id: str,
    *,
    starter: Callable[..., Any],
) -> StepRunResponse:
    """Start one supplier step manually and return its owner descriptor."""
    supplier_id = require_supplier_id(supplier)
    info = get_supplier(data_dir, supplier_id)
    if step_id == SESSION_STEP:
        return _run_supplier_session(info, starter=starter)
    bindings = supplier_step_bindings(info)
    binding = find_binding(bindings, step_id)
    if binding is None:
        raise SupplierError(f"шаг {step_id!r} не входит в рецепт поставщика {supplier_id}")
    deployment = _TICK_DEPLOYMENTS.get(binding.work_type)
    if deployment is None:
        raise SupplierError(f"для шага {step_id!r} нет deployment тика")
    owner = supplier_owner_id(info.id)
    parameters = {
        "scheduled_tick": False,
        "supplier": info.id,
        "step": binding.id,
    }
    try:
        result = starter(deployment, parameters=parameters, timeout=0)
    except Exception as ex:
        logger.bind(
            supplier=info.id,
            owner=owner,
            step=binding.id,
            deployment=deployment,
            error=ex,
            error_type=type(ex).__name__,
        ).error("Не удалось запустить ручной тик шага {} поставщика {}", binding.id, info.id)
        raise StepRunError("step run unavailable") from ex
    return StepRunResponse(
        profile_id=owner,
        step=binding.id,
        flow_run_id=_flow_run_id(result),
    )


def _run_supplier_session(
    supplier: Any,
    *,
    starter: Callable[..., Any],
) -> StepRunResponse:
    """Start the supplier session deployment manually and return its owner."""
    owner = supplier_owner_id(supplier.id)
    parameters = {
        "scheduled_tick": False,
        "supplier": supplier.id,
    }
    try:
        result = starter(SESSION_DEPLOYMENT, parameters=parameters, timeout=0)
    except Exception as ex:
        logger.bind(
            supplier=supplier.id,
            owner=owner,
            step=SESSION_STEP,
            deployment=SESSION_DEPLOYMENT,
            error=ex,
            error_type=type(ex).__name__,
        ).error("Не удалось запустить сессию поставщика {}", supplier.id)
        raise StepRunError("step run unavailable") from ex
    return StepRunResponse(
        profile_id=owner,
        step=SESSION_STEP,
        flow_run_id=_flow_run_id(result),
    )


def _flow_run_id(result: object) -> str | None:
    """Extract a flow run id from a Prefect response or a test double."""
    if result is None:
        return None
    if isinstance(result, str):
        return result or None
    value = result.get("id") if isinstance(result, Mapping) else getattr(result, "id", None)
    return None if value is None else str(value)


__all__ = ["run_step"]
