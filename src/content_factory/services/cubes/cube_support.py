"""Shared settings and outcome helpers of the universal cubes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from content_factory.config.settings import GeneratorSettings, load_generator_settings
from content_factory.exceptions.cubes import CubePermanentError
from content_factory.exceptions.errors import ConfigError
from content_factory.schemas.cubes.contract import (
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
)

_PRINTABLE_KEY_RANGE = range(33, 127)


def _load_settings(settings: GeneratorSettings | None) -> GeneratorSettings:
    """Use explicit settings or read the environment safely."""
    if settings is not None:
        return settings
    try:
        return load_generator_settings()
    except ConfigError as ex:
        raise CubePermanentError(str(ex)) from ex


def _secret_text(raw: object) -> str | None:
    """Return the secret text of a SecretStr or plain string."""
    if raw is None:
        return None
    getter = getattr(raw, "get_secret_value", None)
    value = getter() if callable(getter) else raw
    if not isinstance(value, str) or not value:
        return None
    return value


def _require_key(settings: GeneratorSettings) -> str:
    """Return the validated OpenAI API key or raise a permanent config error."""
    value = _secret_text(settings.api_key)
    if value is None:
        raise CubePermanentError("не задан OPENAI_API_KEY")
    if any(ord(char) not in _PRINTABLE_KEY_RANGE for char in value):
        raise CubePermanentError("ключ OpenAI содержит недопустимые символы")
    return value


def _base_url(settings: GeneratorSettings) -> str:
    """Return the validated OpenAI-compatible base URL without a trailing slash."""
    url = getattr(settings, "api_url", None)
    if not isinstance(url, str) or not url.strip():
        raise CubePermanentError("не задан OPENAI_BASE_URL")
    return url.rstrip("/")


def _outcome(
    item: CubeItem,
    status: CubeOutcomeStatus,
    *,
    outputs: Mapping[str, Any] | None = None,
    reason: str | None = None,
) -> CubeOutcome:
    """Build one cube outcome with optional outputs and reason."""
    return CubeOutcome(
        key=item.key,
        status=status,
        outputs=outputs or {},
        reason=reason,
    )
