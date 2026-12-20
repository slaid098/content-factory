"""Batch-level validation shared by the cube executor and the pure cubes."""

from __future__ import annotations

from collections.abc import Sequence

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import CubeItem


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
