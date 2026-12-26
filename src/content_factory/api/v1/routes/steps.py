"""Production step endpoints."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi import Path as PathParam
from loguru import logger

from content_factory.api.v1.routes.content import (
    profile_id_from_segments,
    require_delivery_token,
    require_safe_profile_id,
)
from content_factory.config.runtime import load_runtime_config
from content_factory.config.settings import Settings
from content_factory.constants import CONFIG_DIR, CONFIG_FILENAME
from content_factory.exceptions.errors import (
    ConfigError,
    DatabaseError,
    ProfileStorageError,
    ProfileValidationError,
    StepRunError,
    SupplierError,
)
from content_factory.exceptions.generator import ProfileError
from content_factory.flows.step_run.flow import start_tick_deployment
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.steps.api import (
    ITEMS_DEFAULT_LIMIT,
    ITEMS_MAX_LIMIT,
    JOURNAL_DEFAULT_LIMIT,
    JOURNAL_MAX_LIMIT,
    ProductionItemsResponse,
    ProductionJournalResponse,
    StepModeRequest,
    StepRunResponse,
    StepsResponse,
    StepView,
)
from content_factory.schemas.steps.settings import require_step_id
from content_factory.schemas.suppliers.api import SuppliersResponse, SupplierView
from content_factory.schemas.suppliers.registry import (
    require_supplier_id as require_safe_supplier_id,
)
from content_factory.services.steps import (
    list_profile_items,
    list_profile_journal,
    list_step_views,
    reset_profile,
    reset_step,
    run_step,
    update_profile_mode,
    update_step_mode,
)
from content_factory.services.suppliers import (
    get_supplier_view,
    list_supplier_views,
    reset_supplier_step,
    update_supplier_step_mode,
)
from content_factory.utils.storage import log_storage_failure

steps_router = APIRouter()

_AUTH_RESPONSES: dict[int | str, dict[str, str]] = {
    status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid token"},
    status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Delivery is disabled"},
}


@steps_router.get(
    "/production/steps",
    response_model=StepsResponse,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "Steps cannot be read"},
    },
)
def list_steps(
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> StepsResponse:
    """Return every profile and step with its effective settings and guard state."""
    global_config = _context(settings)
    try:
        return StepsResponse(steps=list_step_views(settings.data_dir, global_config))
    except ProfileStorageError as ex:
        log_storage_failure(ex, "прочитать", subject="настройки шагов")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="steps unavailable",
        ) from ex


@steps_router.put(
    "/production/profiles/{profile_id}/mode",
    response_model=StepsResponse,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": ("Unsafe id, missing profile, invalid mode or uniq target")
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The modes cannot be written"},
    },
)
def put_profile_mode_by_id(
    profile_id: Annotated[str, PathParam(min_length=1, max_length=201)],
    payload: StepModeRequest,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> StepsResponse:
    """Switch every pipeline step by canonical flat id or legacy alias."""
    require_safe_profile_id(profile_id)
    global_config = _context(settings)
    try:
        return StepsResponse(
            steps=update_profile_mode(
                settings.data_dir,
                profile_id,
                payload.mode,
                config=global_config,
                target=payload.target,
            )
        )
    except ProfileValidationError as ex:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(ex),
        ) from ex
    except ProfileError as ex:
        raise _missing_profile(ex, profile_id) from ex
    except ProfileStorageError as ex:
        log_storage_failure(ex, "сохранить", subject="режим профиля")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="profile mode write failed",
        ) from ex


@steps_router.post(
    "/production/profiles/{profile_id}/reset",
    response_model=StepsResponse,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"description": "Unsafe id or missing profile"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The steps cannot be reset"},
    },
)
def post_profile_reset_by_id(
    profile_id: Annotated[str, PathParam(min_length=1, max_length=201)],
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> StepsResponse:
    """Clear every pipeline guard by canonical flat id or legacy alias."""
    require_safe_profile_id(profile_id)
    global_config = _context(settings)
    try:
        return StepsResponse(
            steps=reset_profile(
                settings.data_dir,
                profile_id,
                config=global_config,
            )
        )
    except ProfileError as ex:
        raise _missing_profile(ex, profile_id) from ex
    except ProfileStorageError as ex:
        log_storage_failure(ex, "сбросить", subject="режим профиля")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="profile reset failed",
        ) from ex


@steps_router.put(
    "/production/steps/{profile_id}/{step}",
    response_model=StepView,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": ("Unsafe id, missing profile, unknown step, invalid mode or uniq target")
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The mode cannot be written"},
    },
)
def put_step_mode_by_id(
    profile_id: Annotated[str, PathParam(min_length=1, max_length=201)],
    step: str,
    payload: StepModeRequest,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> StepView:
    """Switch one step by canonical flat id or legacy alias."""
    require_safe_profile_id(profile_id)
    step_id = _step(step)
    global_config = _context(settings)
    try:
        return update_step_mode(
            settings.data_dir,
            profile_id,
            step_id,
            payload.mode,
            config=global_config,
            target=payload.target,
            refill_at=payload.refill_at,
        )
    except ProfileValidationError as ex:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(ex),
        ) from ex
    except ProfileError as ex:
        raise _missing_profile(ex, profile_id) from ex
    except ProfileStorageError as ex:
        log_storage_failure(ex, "сохранить", subject="настройки шагов")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="step write failed",
        ) from ex


@steps_router.post(
    "/production/steps/{profile_id}/{step}/reset",
    response_model=StepView,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"description": "Unsafe id, missing profile or step"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The step cannot be reset"},
    },
)
def post_step_reset_by_id(
    profile_id: Annotated[str, PathParam(min_length=1, max_length=201)],
    step: str,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> StepView:
    """Clear one guard and restore its default by canonical id or legacy alias."""
    require_safe_profile_id(profile_id)
    step_id = _step(step)
    global_config = _context(settings)
    try:
        return reset_step(settings.data_dir, profile_id, step_id, config=global_config)
    except ProfileError as ex:
        raise _missing_profile(ex, profile_id) from ex
    except ProfileStorageError as ex:
        log_storage_failure(ex, "сбросить", subject="настройки шагов")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="step reset failed",
        ) from ex


@steps_router.put(
    "/production/profiles/{category}/{name}/mode",
    response_model=StepsResponse,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": ("Unsafe id, missing profile, invalid mode or uniq target")
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The modes cannot be written"},
    },
)
def put_profile_mode(
    category: Annotated[str, PathParam(min_length=1, max_length=100)],
    name: Annotated[str, PathParam(min_length=1, max_length=100)],
    payload: StepModeRequest,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> StepsResponse:
    """Switch every pipeline step of one profile between ``manual`` and ``auto``.

    An explicit target is written to the uniq step. The uniq step may enter
    ``auto`` only when its effective target is positive.
    """
    profile_id = _profile_id(category, name)
    global_config = _context(settings)
    try:
        return StepsResponse(
            steps=update_profile_mode(
                settings.data_dir,
                profile_id,
                payload.mode,
                config=global_config,
                target=payload.target,
            )
        )
    except ProfileValidationError as ex:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(ex),
        ) from ex
    except ProfileError as ex:
        raise _missing_profile(ex, profile_id) from ex
    except ProfileStorageError as ex:
        log_storage_failure(ex, "сохранить", subject="режим профиля")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="profile mode write failed",
        ) from ex


@steps_router.post(
    "/production/profiles/{category}/{name}/reset",
    response_model=StepsResponse,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"description": "Unsafe id or missing profile"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The steps cannot be reset"},
    },
)
def post_profile_reset(
    category: Annotated[str, PathParam(min_length=1, max_length=100)],
    name: Annotated[str, PathParam(min_length=1, max_length=100)],
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> StepsResponse:
    """Clear the guard of every pipeline step of one profile."""
    profile_id = _profile_id(category, name)
    global_config = _context(settings)
    try:
        return StepsResponse(
            steps=reset_profile(
                settings.data_dir,
                profile_id,
                config=global_config,
            )
        )
    except ProfileError as ex:
        raise _missing_profile(ex, profile_id) from ex
    except ProfileStorageError as ex:
        log_storage_failure(ex, "сбросить", subject="режим профиля")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="profile reset failed",
        ) from ex


@steps_router.put(
    "/production/steps/{category}/{name}/{step}",
    response_model=StepView,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": ("Unsafe id, missing profile, unknown step, invalid mode or uniq target")
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The mode cannot be written"},
    },
)
def put_step_mode(
    category: Annotated[str, PathParam(min_length=1, max_length=100)],
    name: Annotated[str, PathParam(min_length=1, max_length=100)],
    step: str,
    payload: StepModeRequest,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> StepView:
    """Switch one profile and step between ``manual`` and ``auto``.

    An optional target is written together with the mode. The uniq step may
    enter ``auto`` only when its effective target is positive.
    """
    profile_id = _profile_id(category, name)
    step_id = _step(step)
    global_config = _context(settings)
    try:
        return update_step_mode(
            settings.data_dir,
            profile_id,
            step_id,
            payload.mode,
            config=global_config,
            target=payload.target,
            refill_at=payload.refill_at,
        )
    except ProfileValidationError as ex:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(ex),
        ) from ex
    except ProfileError as ex:
        raise _missing_profile(ex, profile_id) from ex
    except ProfileStorageError as ex:
        log_storage_failure(ex, "сохранить", subject="настройки шагов")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="step write failed",
        ) from ex


@steps_router.post(
    "/production/steps/{category}/{name}/{step}/reset",
    response_model=StepView,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {"description": "Unsafe id, missing profile or step"},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The step cannot be reset"},
    },
)
def post_step_reset(
    category: Annotated[str, PathParam(min_length=1, max_length=100)],
    name: Annotated[str, PathParam(min_length=1, max_length=100)],
    step: str,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> StepView:
    """Clear the guard counters and restore the default mode of the step."""
    profile_id = _profile_id(category, name)
    step_id = _step(step)
    global_config = _context(settings)
    try:
        return reset_step(settings.data_dir, profile_id, step_id, config=global_config)
    except ProfileError as ex:
        raise _missing_profile(ex, profile_id) from ex
    except ProfileStorageError as ex:
        log_storage_failure(ex, "сбросить", subject="настройки шагов")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="step reset failed",
        ) from ex


@steps_router.post(
    "/production/steps/{category}/{name}/{step}/run",
    response_model=StepRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": "Unsafe id, missing profile or unknown recipe step"
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "Delivery is disabled or the tick cannot be started"
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The run cannot be started"},
    },
)
def post_step_run(
    category: Annotated[str, PathParam(min_length=1, max_length=100)],
    name: Annotated[str, PathParam(min_length=1, max_length=100)],
    step: str,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> StepRunResponse:
    """Start a manual run of one recipe step without touching its guard."""
    profile_id = _profile_id(category, name)
    step_id = _step(step)
    _context(settings)
    try:
        return run_step(
            settings.data_dir,
            profile_id,
            step_id,
            starter=start_tick_deployment,
        )
    except StepRunError as ex:
        logger.bind(
            profile_id=profile_id,
            step=step_id,
            error=ex,
            error_type=type(ex).__name__,
        ).error("Ручной запуск шага недоступен")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="step run unavailable",
        ) from ex
    except ProfileError as ex:
        raise _missing_profile(ex, profile_id) from ex
    except (DatabaseError, OSError, ConfigError) as ex:
        log_storage_failure(ex, "запустить", subject="шаг")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="step run failed",
        ) from ex


@steps_router.get(
    "/production/profiles/{category}/{name}/items",
    response_model=ProductionItemsResponse,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": "Unsafe id, missing or broken profile"
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "Items cannot be read"},
    },
)
def get_profile_items(
    category: Annotated[str, PathParam(min_length=1, max_length=100)],
    name: Annotated[str, PathParam(min_length=1, max_length=100)],
    settings: Annotated[Settings, Depends(require_delivery_token)],
    limit: Annotated[int, Query(ge=1, le=ITEMS_MAX_LIMIT)] = ITEMS_DEFAULT_LIMIT,
) -> ProductionItemsResponse:
    """Return the newest item queue rows of one profile without writing."""
    profile_id = _profile_id(category, name)
    try:
        return list_profile_items(settings.data_dir, profile_id, limit=limit)
    except ProfileError as ex:
        raise _missing_profile(ex, profile_id) from ex
    except (DatabaseError, OSError, ConfigError) as ex:
        log_storage_failure(ex, "прочитать", subject="элементы профиля")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="items unavailable",
        ) from ex


@steps_router.get(
    "/production/profiles/{category}/{name}/journal",
    response_model=ProductionJournalResponse,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": "Unsafe id, missing or broken profile"
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "Journal cannot be read"},
    },
)
def get_profile_journal(
    category: Annotated[str, PathParam(min_length=1, max_length=100)],
    name: Annotated[str, PathParam(min_length=1, max_length=100)],
    settings: Annotated[Settings, Depends(require_delivery_token)],
    limit: Annotated[int, Query(ge=1, le=JOURNAL_MAX_LIMIT)] = JOURNAL_DEFAULT_LIMIT,
) -> ProductionJournalResponse:
    """Return the newest journal events of one profile without writing."""
    profile_id = _profile_id(category, name)
    try:
        return list_profile_journal(settings.data_dir, profile_id, limit=limit)
    except ProfileError as ex:
        raise _missing_profile(ex, profile_id) from ex
    except (DatabaseError, OSError, ConfigError) as ex:
        log_storage_failure(ex, "прочитать", subject="журнал профиля")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="journal unavailable",
        ) from ex


@steps_router.get(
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
    """Return every supplier with its variants, prompts and refill status."""
    global_config = _context(settings)
    try:
        return SuppliersResponse(suppliers=list_supplier_views(settings.data_dir, global_config))
    except ProfileStorageError as ex:
        log_storage_failure(ex, "прочитать", subject="поставщики")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="suppliers unavailable",
        ) from ex


@steps_router.get(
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
    supplier_id: Annotated[str, PathParam(min_length=1, max_length=100)],
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> SupplierView:
    """Return one supplier with its variants, prompts and refill status."""
    sid = _supplier_id(supplier_id)
    global_config = _context(settings)
    try:
        return get_supplier_view(settings.data_dir, sid, global_config)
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


@steps_router.post(
    "/production/suppliers/{supplier_id}/{step}/run",
    response_model=StepRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": "Unsafe supplier or step id, missing supplier or unknown recipe step"
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "Delivery is disabled or the tick cannot be started"
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The run cannot be started"},
    },
)
def post_supplier_step_run(
    supplier_id: Annotated[str, PathParam(min_length=1, max_length=100)],
    step: str,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> StepRunResponse:
    """Start a manual run of one supplier recipe step without touching its guard."""
    sid = _supplier_id(supplier_id)
    step_id = _step(step)
    _context(settings)
    try:
        return run_step(
            settings.data_dir,
            "",
            step_id,
            supplier=sid,
            starter=start_tick_deployment,
        )
    except StepRunError as ex:
        logger.bind(
            supplier=sid,
            step=step_id,
            error=ex,
            error_type=type(ex).__name__,
        ).error("Ручной запуск шага поставщика недоступен")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="step run unavailable",
        ) from ex
    except (SupplierError, ProfileError) as ex:
        raise _supplier_step_error(ex, sid, step_id) from ex
    except (DatabaseError, OSError, ConfigError) as ex:
        log_storage_failure(ex, "запустить", subject="шаг поставщика")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="step run failed",
        ) from ex


@steps_router.put(
    "/production/suppliers/{supplier_id}/{step}",
    response_model=StepView,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": "Unsafe supplier or step id, missing supplier or unknown step"
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The mode cannot be written"},
    },
)
@steps_router.put(
    "/production/suppliers/{supplier_id}/{step}/mode",
    response_model=StepView,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": "Unsafe supplier or step id, missing supplier or unknown step"
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The mode cannot be written"},
    },
)
def put_supplier_step_mode(
    supplier_id: Annotated[str, PathParam(min_length=1, max_length=100)],
    step: str,
    payload: StepModeRequest,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> StepView:
    """Switch one supplier recipe step mode and keep its other settings."""
    sid = _supplier_id(supplier_id)
    step_id = _step(step)
    global_config = _context(settings)
    try:
        return update_supplier_step_mode(
            settings.data_dir,
            sid,
            step_id,
            payload.mode,
            config=global_config,
            target=payload.target,
            refill_at=payload.refill_at,
        )
    except ProfileValidationError as ex:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(ex),
        ) from ex
    except (SupplierError, ProfileError) as ex:
        raise _supplier_step_error(ex, sid, step_id) from ex
    except ProfileStorageError as ex:
        log_storage_failure(ex, "сохранить", subject="настройки шага поставщика")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="step write failed",
        ) from ex


@steps_router.post(
    "/production/suppliers/{supplier_id}/{step}/reset",
    response_model=StepView,
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": "Unsafe supplier or step id, missing supplier or unknown step"
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The step cannot be reset"},
    },
)
def post_supplier_step_reset(
    supplier_id: Annotated[str, PathParam(min_length=1, max_length=100)],
    step: str,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> StepView:
    """Clear one supplier step guard and restore its default mode."""
    sid = _supplier_id(supplier_id)
    step_id = _step(step)
    global_config = _context(settings)
    try:
        return reset_supplier_step(
            settings.data_dir,
            sid,
            step_id,
            config=global_config,
        )
    except (SupplierError, ProfileError) as ex:
        raise _supplier_step_error(ex, sid, step_id) from ex
    except ProfileStorageError as ex:
        log_storage_failure(ex, "сбросить", subject="настройки шага поставщика")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="step reset failed",
        ) from ex


def _step(step: str) -> str:
    """Validate a dynamic step path segment and return its stored id."""
    try:
        return require_step_id(step)
    except ValueError as ex:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(ex),
        ) from ex


def _profile_id(category: str, name: str) -> str:
    """Build and validate a profile id from two path segments."""
    return profile_id_from_segments(category, name)


def _missing_profile(ex: ProfileError, profile_id: str) -> HTTPException:
    """Map a missing or broken profile to 422 without exposing details."""
    logger.bind(
        profile_id=profile_id,
        error=ex,
        error_type=type(ex).__name__,
    ).warning("Профиль шага недоступен")
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="profile not found",
    )


def _supplier_id(supplier_id: str) -> str:
    """Validate a supplier path segment and return its safe id."""
    try:
        return require_safe_supplier_id(supplier_id)
    except SupplierError as ex:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="unsafe supplier id",
        ) from ex


def _supplier_step_error(
    ex: Exception,
    supplier_id: str,
    step_id: str,
) -> HTTPException:
    """Map a missing or broken supplier or step to 422 without details."""
    logger.bind(
        supplier=supplier_id,
        step=step_id,
        error=ex,
        error_type=type(ex).__name__,
    ).warning("Шаг поставщика недоступен")
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="supplier step not found",
    )


def _context(settings: Settings) -> GeneratorConfig:
    """Read the global generator goal and threshold of the runtime config."""
    try:
        runtime = load_runtime_config(
            settings.data_dir / CONFIG_DIR / CONFIG_FILENAME,
            seed=False,
        )
    except ConfigError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).error(
            "Не удалось прочитать настройки шагов"
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="steps unavailable",
        ) from ex
    return runtime.generator


__all__ = ["steps_router"]
