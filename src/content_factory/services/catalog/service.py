"""Theme and language catalogs of the profile registry.

Themes are free-form user values; languages may only be added from the static
catalog in :mod:`content_factory.constants.languages`. A catalog value that a
profile references cannot be deleted: the operation fails with a conflict and
there is no archive state.

The ``languages`` table is also the source of the General refill: a row means
the language is enabled and its ``stock_target`` is the goal of the General
stock, replacing the old ``RuntimeSettings.languages`` list.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from content_factory.constants import (
    DB_DIR,
    DB_FILENAME,
    LANGUAGE_LABELS,
    NICHE_CODE_RE,
)
from content_factory.db.connection import connect, connect_readonly, db_exists
from content_factory.db.errors import DatabaseError
from content_factory.db.profiles import (
    count_profiles_by_language,
    count_profiles_by_theme,
    get_language,
    get_theme,
    insert_language,
    update_language_target,
    upsert_theme,
)
from content_factory.db.profiles import delete_language as delete_language_row
from content_factory.db.profiles import delete_theme as delete_theme_row
from content_factory.db.profiles import list_languages as read_languages
from content_factory.db.profiles import list_themes as read_themes
from content_factory.exceptions.errors import (
    CatalogConflictError,
    CatalogNotFoundError,
    CatalogValidationError,
)
from content_factory.schemas.config.runtime import LanguageConfig
from content_factory.schemas.profiles.registry import LanguageEntry, ThemeEntry

if TYPE_CHECKING:
    from collections.abc import Iterator

    from content_factory.schemas.database.port import Connection

_MAX_TITLE = 80


def list_themes(data_dir: Path) -> tuple[ThemeEntry, ...]:
    """Return every theme of the catalog, sorted by title."""
    with _connection(data_dir) as connection:
        return read_themes(connection)


def list_languages(data_dir: Path) -> tuple[LanguageEntry, ...]:
    """Return every language added to the system, sorted by title."""
    with _connection(data_dir) as connection:
        return read_languages(connection)


def language_catalog() -> tuple[LanguageEntry, ...]:
    """Return the supported languages a new language may be added from."""
    return tuple(
        LanguageEntry(code=code, title=title, stock_target=0)
        for code, title in sorted(LANGUAGE_LABELS.items(), key=lambda item: item[1])
    )


def add_theme(data_dir: Path, code: str, title: str) -> ThemeEntry:
    """Add a theme to the catalog.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        code: Lowercase theme code such as ``psychology``.
        title: Human-readable title.

    Returns:
        The stored theme.

    Raises:
        CatalogValidationError: The code or title is invalid.
        CatalogConflictError: The code is already in the catalog.
    """
    theme_code = _theme_code(code)
    theme_title = _title(title)
    with _connection(data_dir) as connection:
        if get_theme(connection, theme_code) is not None:
            raise CatalogConflictError(f"тема уже есть: {theme_code}")
        upsert_theme(connection, theme_code, theme_title)
        connection.commit()
    return ThemeEntry(code=theme_code, title=theme_title)


def delete_theme(data_dir: Path, code: str) -> None:
    """Delete an unused theme from the catalog.

    Raises:
        CatalogNotFoundError: The theme is absent.
        CatalogConflictError: A profile still uses the theme.
    """
    with _connection(data_dir) as connection:
        if get_theme(connection, code) is None:
            raise CatalogNotFoundError(f"тема не найдена: {code}")
        used = count_profiles_by_theme(connection, code)
        if used > 0:
            raise CatalogConflictError(
                f"тему {code} используют профили ({used}); сначала смените их тему"
            )
        delete_theme_row(connection, code)
        connection.commit()


def add_language(data_dir: Path, code: str, stock_target: int = 0) -> LanguageEntry:
    """Add a supported language to the system.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        code: Language code from :data:`LANGUAGE_LABELS`.
        stock_target: General stock goal of the language.

    Returns:
        The stored language.

    Raises:
        CatalogValidationError: The code is outside the catalog or the target
            is out of range.
        CatalogConflictError: The language is already added.
    """
    label = LANGUAGE_LABELS.get(code)
    if label is None:
        raise CatalogValidationError(f"язык {code!r} отсутствует в каталоге")
    target = _stock_target(stock_target)
    with _connection(data_dir) as connection:
        if get_language(connection, code) is not None:
            raise CatalogConflictError(f"язык уже добавлен: {code}")
        insert_language(
            connection,
            LanguageEntry(code=code, title=label, stock_target=target),
        )
        connection.commit()
    return LanguageEntry(code=code, title=label, stock_target=target)


def update_language(data_dir: Path, code: str, stock_target: int) -> LanguageEntry:
    """Change the General stock target of an added language.

    Raises:
        CatalogNotFoundError: The language is not added.
        CatalogValidationError: The target is out of range.
    """
    target = _stock_target(stock_target)
    with _connection(data_dir) as connection:
        entry = get_language(connection, code)
        if entry is None:
            raise CatalogNotFoundError(f"язык не добавлен: {code}")
        update_language_target(connection, code, target)
        connection.commit()
    return LanguageEntry(code=entry.code, title=entry.title, stock_target=target)


def delete_language(data_dir: Path, code: str) -> None:
    """Delete an unused language from the system.

    Raises:
        CatalogNotFoundError: The language is not added.
        CatalogConflictError: A profile still uses the language.
    """
    with _connection(data_dir) as connection:
        if get_language(connection, code) is None:
            raise CatalogNotFoundError(f"язык не добавлен: {code}")
        used = count_profiles_by_language(connection, code)
        if used > 0:
            raise CatalogConflictError(
                f"язык {code} используют профили ({used}); сначала смените их язык"
            )
        delete_language_row(connection, code)
        connection.commit()


def general_languages(data_dir: Path) -> dict[str, LanguageConfig]:
    """Return the added languages as the General refill configuration.

    Every stored row is enabled: deleting a language is how it is switched
    off now that ``RuntimeSettings.languages`` is no longer a second list.
    A missing or unreadable database has no catalog, so the read-only callers
    get an empty mapping instead of a created data directory.
    """
    return {
        entry.code: LanguageConfig(enabled=True, stock_target=entry.stock_target)
        for entry in _read_languages_safely(data_dir)
    }


def language_titles(data_dir: Path) -> dict[str, str]:
    """Return the display title of every added language."""
    return {entry.code: entry.title for entry in _read_languages_safely(data_dir)}


def _read_languages_safely(data_dir: Path) -> tuple[LanguageEntry, ...]:
    """Read the catalog of languages without creating the database."""
    path = data_dir / DB_DIR / DB_FILENAME
    if not db_exists(path):
        return ()
    try:
        connection = connect_readonly(path)
    except DatabaseError:
        return ()
    try:
        return read_languages(connection)
    except DatabaseError:
        return ()
    finally:
        connection.close()


def validate_values(data_dir: Path, *, theme: str, language: str) -> None:
    """Check that a theme and a language are both in the catalogs.

    Raises:
        CatalogValidationError: The theme or the language is not added.
    """
    with _connection(data_dir) as connection:
        if get_theme(connection, theme) is None:
            raise CatalogValidationError(
                f"тема {theme!r} не добавлена в настройках; сначала добавьте её"
            )
        if get_language(connection, language) is None:
            raise CatalogValidationError(
                f"язык {language!r} не добавлен в настройках; сначала добавьте его"
            )


def _theme_code(code: str) -> str:
    """Validate a theme code."""
    value = code.strip()
    if NICHE_CODE_RE.fullmatch(value) is None:
        raise CatalogValidationError(
            f"код темы должен состоять из строчных латинских букв, цифр, '-' и '_': {code!r}"
        )
    return value


def _title(title: str) -> str:
    """Validate a display title."""
    value = title.strip()
    if not value or len(value) > _MAX_TITLE:
        raise CatalogValidationError(f"название должно быть длиной 1..{_MAX_TITLE} символов")
    return value


def _stock_target(value: int) -> int:
    """Validate a General stock target."""
    if not 0 <= value <= 100_000:
        raise CatalogValidationError("целевой остаток должен быть от 0 до 100000")
    return value


@contextmanager
def _connection(data_dir: Path) -> Iterator[Connection]:
    """Open the operational database and close it on exit."""
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        yield connection
    finally:
        connection.close()


__all__ = [
    "add_language",
    "add_theme",
    "delete_language",
    "delete_theme",
    "general_languages",
    "language_catalog",
    "language_titles",
    "list_languages",
    "list_themes",
    "update_language",
]
