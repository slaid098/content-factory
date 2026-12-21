"""Errors of the cube batch execution capsule."""

from __future__ import annotations

from content_factory.exceptions.errors import ContentFactoryError


class CubeError(ContentFactoryError):
    """Base error of the cube contract, registry and pure cubes."""


class CubeTransientError(CubeError):
    """A cube batch failed for a temporary reason and may run on the next tick."""


class CubePermanentError(CubeError):
    """A cube batch or item failed for a reason a retry cannot fix."""


class InputPathError(ValueError):
    """An item file path is missing, malformed or escapes allowed roots."""


class ToolUnavailableError(Exception):
    """An external tool cannot start or did not finish in time."""


class MediaReadError(Exception):
    """An external tool reported unreadable or malformed media."""


class StyleError(ValueError):
    """The data style or its template values cannot be rendered."""
