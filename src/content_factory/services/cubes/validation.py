"""Batch-level validation shared by the cube executor and the pure cubes."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import CubeItem


def _is_json_value(value: object) -> bool:
    """Return whether *value* is a JSON-compatible value."""
    if value is None or isinstance(value, (bool, int, str)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_is_json_value(item) for item in value)
    if isinstance(value, Mapping):
        return all(isinstance(key, str) and _is_json_value(item) for key, item in value.items())
    return False


def validate_unique_items(items: Sequence[CubeItem]) -> None:
    """Reject a batch that contains the same item key more than once.

    Raises:
        CubePermanentError: Two items share a key.
    """
    seen: set[str] = set()
    for item in items:
        if item.key in seen:
            raise CubePermanentError(f"повтор ключа {item.key!r} во входе")
        seen.add(item.key)
