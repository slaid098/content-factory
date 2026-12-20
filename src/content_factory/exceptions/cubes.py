"""Errors of the cube batch execution capsule."""

from __future__ import annotations

from content_factory.exceptions.errors import ContentFactoryError


class CubeError(ContentFactoryError):
    """Base error of the cube contract, registry and pure cubes."""


class CubeTransientError(CubeError):
    """A cube batch failed for a temporary reason and may run on the next tick."""


class CubePermanentError(CubeError):
    """A cube batch or item failed for a reason a retry cannot fix."""
