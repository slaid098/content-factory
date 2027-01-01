"""Runtime settings endpoints."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path as FilePath
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Response, status
from loguru import logger
from pydantic import ValidationError

from content_factory.api.v1.routes.content import require_delivery_token
from content_factory.config.settings import Settings, load_generator_settings
from content_factory.constants import LANGUAGE_CODE_RE, NICHE_CODE_RE
from content_factory.exceptions.errors import (
    CatalogConflictError,
    CatalogError,
    CatalogNotFoundError,
    CatalogValidationError,
    ConfigError,
    DatabaseError,
    SettingsValidationError,
    SettingsWriteError,
)
from content_factory.schemas.settings.api import (
    GeneratorSettingsResponse,
    RuntimeSettings,
    SettingsApplyResponse,
    SettingsPreviewResponse,
)
from content_factory.schemas.settings.overview import SettingsOverviewResponse
from content_factory.schemas.settings.registry import (
    LanguageCatalogItem,
    LanguageCatalogResponse,
    LanguageCreateRequest,
    LanguageResponse,
    LanguagesResponse,
    LanguageTargetRequest,
    ThemeCreateRequest,
    ThemeResponse,
    ThemesResponse,
)
from content_factory.services.catalog import (
    add_language,
    add_theme,
    delete_language,
    delete_theme,
    language_catalog,
    list_languages,
    list_themes,
    update_language,
)
from content_factory.services.settings import (
    apply_settings,
    preview_settings,
    read_settings,
)
from content_factory.services.settings import read_only_settings as read_settings_overview

settings_router = APIRouter()

_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid token"},
    status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Delivery is disabled"},
}
_READ_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_RESPONSES,
    status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "Settings cannot be read"},
}
_EDIT_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_RESPONSES,
    status.HTTP_422_UNPROCESSABLE_ENTITY: {"description": "Invalid settings"},
    status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "Settings cannot be written"},
}


@settings_router.get(
    "/content/settings",
    response_model=RuntimeSettings,
    responses=_READ_RESPONSES,
)
def get_settings(
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> RuntimeSettings:
    """Return the safe editable slice of the runtime configuration."""
    try:
        return read_settings(settings.data_dir)
    except ConfigError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).error("Не удалось прочитать настройки")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(ex),
        ) from ex


@settings_router.get(
    "/content/settings/generator",
    response_model=GeneratorSettingsResponse,
    responses=_READ_RESPONSES,
)
def get_generator_settings(
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> GeneratorSettingsResponse:
    """Return the safe read-only slice of the generator settings."""
    try:
        generator = load_generator_settings()
    except ConfigError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).error(
            "Не удалось прочитать настройки генератора"
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="generator settings unavailable",
        ) from ex
    return GeneratorSettingsResponse(
        rent_pool_size=generator.rent_pool_size,
        videos_per_server=generator.videos_per_server,
        max_servers=generator.max_servers,
        items_per_server=generator.items_per_server,
        session_max_minutes=generator.session_max_minutes,
        session_max_rejects=generator.session_max_rejects,
        session_max_cost_cents=generator.session_max_cost_cents,
        offer_refresh_seconds=generator.offer_refresh_seconds,
        server_ready_timeout=generator.server_ready_timeout,
        comfy_health_timeout=generator.comfy_health_timeout,
        comfy_job_timeout=generator.comfy_job_timeout,
        comfy_health_interval=generator.comfy_health_interval,
        max_cost_per_hour=generator.max_cost_per_hour,
        stale_instance_hours=generator.stale_instance_hours,
        safety_enabled=generator.safety_enabled,
        safety_frames=generator.safety_frames,
        safety_threshold=generator.safety_threshold,
        safety_nude_threshold=generator.safety_nude_threshold,
        safety_frame_attempts=generator.safety_frame_attempts,
        model=generator.model,
    )


@settings_router.get(
    "/content/settings/readonly",
    response_model=SettingsOverviewResponse,
    responses=_READ_RESPONSES,
)
def get_readonly_settings(
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> SettingsOverviewResponse:
    """Return the safe read-only values from config, env, DB and Prefect."""
    return _overview(settings.data_dir)


@settings_router.get(
    "/content/settings/overview",
    response_model=SettingsOverviewResponse,
    responses=_READ_RESPONSES,
)
def get_settings_overview(
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> SettingsOverviewResponse:
    """Alias of the read-only safe settings overview."""
    return _overview(settings.data_dir)


def _overview(data_dir: FilePath) -> SettingsOverviewResponse:
    """Build the safe overview and map failures without leaking values."""
    try:
        return read_settings_overview(data_dir)
    except (ConfigError, ValidationError) as ex:
        logger.bind(error_type=type(ex).__name__).error("Не удалось прочитать обзор настроек")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="settings unavailable",
        ) from ex


@settings_router.post(
    "/content/settings/preview",
    response_model=SettingsPreviewResponse,
    responses=_EDIT_RESPONSES,
)
def preview(
    payload: RuntimeSettings,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> SettingsPreviewResponse:
    """Validate the settings and return a unified diff without writing."""
    return _run_edit(lambda: preview_settings(settings.data_dir, payload))


@settings_router.put(
    "/content/settings",
    response_model=SettingsApplyResponse,
    responses=_EDIT_RESPONSES,
)
def apply(
    payload: RuntimeSettings,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> SettingsApplyResponse:
    """Validate the settings, back up the file and replace it atomically."""
    return _run_edit(lambda: apply_settings(settings.data_dir, payload))


@settings_router.get(
    "/content/settings/themes",
    response_model=ThemesResponse,
    responses=_READ_RESPONSES,
)
def get_themes(
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> ThemesResponse:
    """Return every theme of the catalog."""
    themes = _catalog_read(list_themes, settings.data_dir)
    return ThemesResponse(
        themes=tuple(ThemeResponse(code=item.code, title=item.title) for item in themes)
    )


@settings_router.post(
    "/content/settings/themes",
    response_model=ThemeResponse,
    status_code=status.HTTP_201_CREATED,
    responses=_EDIT_RESPONSES,
)
def create_theme(
    payload: ThemeCreateRequest,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> ThemeResponse:
    """Add a theme to the catalog."""
    theme = _catalog_edit(lambda: add_theme(settings.data_dir, payload.code, payload.title))
    return ThemeResponse(code=theme.code, title=theme.title)


@settings_router.delete(
    "/content/settings/themes/{code}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_EDIT_RESPONSES,
)
def remove_theme(
    code: Annotated[str, Path(pattern=NICHE_CODE_RE.pattern)],
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> Response:
    """Delete an unused theme; a used one returns 409."""
    _catalog_edit(lambda: delete_theme(settings.data_dir, code))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@settings_router.get(
    "/content/settings/languages/catalog",
    response_model=LanguageCatalogResponse,
    responses=_READ_RESPONSES,
)
def get_language_catalog(
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> LanguageCatalogResponse:
    """Return the supported languages a new language may be added from."""
    del settings
    return LanguageCatalogResponse(
        languages=tuple(
            LanguageCatalogItem(code=item.code, title=item.title) for item in language_catalog()
        )
    )


@settings_router.get(
    "/content/settings/languages",
    response_model=LanguagesResponse,
    responses=_READ_RESPONSES,
)
def get_languages(
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> LanguagesResponse:
    """Return every language added to the system."""
    languages = _catalog_read(list_languages, settings.data_dir)
    return LanguagesResponse(
        languages=tuple(
            LanguageResponse(
                code=item.code,
                title=item.title,
                stock_target=item.stock_target,
            )
            for item in languages
        )
    )


@settings_router.post(
    "/content/settings/languages",
    response_model=LanguageResponse,
    status_code=status.HTTP_201_CREATED,
    responses=_EDIT_RESPONSES,
)
def create_language(
    payload: LanguageCreateRequest,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> LanguageResponse:
    """Add a supported language to the system."""
    language = _catalog_edit(
        lambda: add_language(settings.data_dir, payload.code, payload.stock_target)
    )
    return LanguageResponse(
        code=language.code,
        title=language.title,
        stock_target=language.stock_target,
    )


@settings_router.put(
    "/content/settings/languages/{code}",
    response_model=LanguageResponse,
    responses=_EDIT_RESPONSES,
)
def change_language(
    code: Annotated[str, Path(pattern=LANGUAGE_CODE_RE.pattern)],
    payload: LanguageTargetRequest,
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> LanguageResponse:
    """Change the General stock target of an added language."""
    language = _catalog_edit(lambda: update_language(settings.data_dir, code, payload.stock_target))
    return LanguageResponse(
        code=language.code,
        title=language.title,
        stock_target=language.stock_target,
    )


@settings_router.delete(
    "/content/settings/languages/{code}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_EDIT_RESPONSES,
)
def remove_language(
    code: Annotated[str, Path(pattern=LANGUAGE_CODE_RE.pattern)],
    settings: Annotated[Settings, Depends(require_delivery_token)],
) -> Response:
    """Delete an unused language; a used one returns 409."""
    _catalog_edit(lambda: delete_language(settings.data_dir, code))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _catalog_read[T](action: Callable[[FilePath], T], data_dir: FilePath) -> T:
    """Read a catalog and map a database failure to HTTP 500."""
    try:
        return action(data_dir)
    except DatabaseError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).error("Не удалось прочитать справочник")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="catalog read failed",
        ) from ex


def _catalog_edit[T](action: Callable[[], T]) -> T:
    """Map catalog validation, absence, conflict and storage failures."""
    try:
        return action()
    except CatalogValidationError as ex:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(ex),
        ) from ex
    except CatalogNotFoundError as ex:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(ex),
        ) from ex
    except CatalogConflictError as ex:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(ex),
        ) from ex
    except CatalogError as ex:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(ex),
        ) from ex
    except DatabaseError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).error("Не удалось записать справочник")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="catalog write failed",
        ) from ex


def _run_edit[T](action: Callable[[], T]) -> T:
    """Map settings validation and write failures to HTTP errors."""
    try:
        return action()
    except (SettingsValidationError, ConfigError) as ex:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(ex),
        ) from ex
    except SettingsWriteError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).error("Не удалось записать настройки")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="settings write failed",
        ) from ex
