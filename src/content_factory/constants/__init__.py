"""Shared constants for the service."""

from content_factory.constants.languages import (
    LANGUAGE_CODE_RE,
    LANGUAGE_LABELS,
    LANGUAGES,
    NICHE_CODE_RE,
    language_for_phrase,
    language_label,
)
from content_factory.constants.paths import (
    ARCHIVE_DIR,
    BUFFER_DIR,
    CONFIG_DIR,
    CONFIG_FILENAME,
    CONTENT_DIR,
    DB_DIR,
    DB_FILENAME,
    GENERATED_DIR,
    INCIDENTS_DIR,
    PREVIEW_DIR,
    PROFILES_DIR,
    QUERIES_DIR,
    SOURCES_DIR,
    UNIQUE_DIR,
)

__all__ = [
    "ARCHIVE_DIR",
    "BUFFER_DIR",
    "CONFIG_DIR",
    "CONFIG_FILENAME",
    "CONTENT_DIR",
    "DB_DIR",
    "DB_FILENAME",
    "GENERATED_DIR",
    "INCIDENTS_DIR",
    "LANGUAGE_CODE_RE",
    "LANGUAGE_LABELS",
    "LANGUAGES",
    "NICHE_CODE_RE",
    "PREVIEW_DIR",
    "PROFILES_DIR",
    "QUERIES_DIR",
    "SOURCES_DIR",
    "UNIQUE_DIR",
    "language_for_phrase",
    "language_label",
]
