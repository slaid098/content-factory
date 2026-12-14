"""Request and response bodies of the theme and language catalogs."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from content_factory.constants import LANGUAGE_CODE_RE, NICHE_CODE_RE

_MAX_TITLE = 80


class ThemeResponse(BaseModel):
    """One theme of the catalog."""

    model_config = ConfigDict(frozen=True)

    code: str
    title: str


class ThemeCreateRequest(BaseModel):
    """Body of ``POST /content/settings/themes``."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    code: str = Field(pattern=NICHE_CODE_RE.pattern, min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=_MAX_TITLE)


class ThemesResponse(BaseModel):
    """Every theme of the catalog."""

    model_config = ConfigDict(frozen=True)

    themes: tuple[ThemeResponse, ...]


class LanguageResponse(BaseModel):
    """One language added to the system with its General stock target."""

    model_config = ConfigDict(frozen=True)

    code: str
    title: str
    stock_target: int = Field(ge=0)


class LanguagesResponse(BaseModel):
    """Every language added to the system."""

    model_config = ConfigDict(frozen=True)

    languages: tuple[LanguageResponse, ...]


class LanguageCatalogItem(BaseModel):
    """One supported language that may be added to the system."""

    model_config = ConfigDict(frozen=True)

    code: str
    title: str


class LanguageCatalogResponse(BaseModel):
    """Supported languages of ``constants/languages.py``."""

    model_config = ConfigDict(frozen=True)

    languages: tuple[LanguageCatalogItem, ...]


class LanguageCreateRequest(BaseModel):
    """Body of ``POST /content/settings/languages``."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    code: str = Field(pattern=LANGUAGE_CODE_RE.pattern)
    stock_target: int = Field(default=0, ge=0, le=100_000)


class LanguageTargetRequest(BaseModel):
    """Body of ``PUT /content/settings/languages/{code}``."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    stock_target: int = Field(ge=0, le=100_000)


__all__ = [
    "LanguageCatalogItem",
    "LanguageCatalogResponse",
    "LanguageCreateRequest",
    "LanguageResponse",
    "LanguagesResponse",
    "LanguageTargetRequest",
    "ThemeCreateRequest",
    "ThemeResponse",
    "ThemesResponse",
]
