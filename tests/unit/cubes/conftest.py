"""Cube test isolation."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from content_factory.services.cubes import reset


@pytest.fixture(autouse=True)
def _clean_cube_registry() -> Iterator[None]:
    """Restore the process cube registry around every test."""
    reset()
    yield
    reset()
