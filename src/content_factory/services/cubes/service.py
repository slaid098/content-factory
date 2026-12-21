"""Orchestration of cube batches and validation of the cube contract."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from content_factory.exceptions.cubes import (
    CubeError,
    CubePermanentError,
    CubeTransientError,
)
from content_factory.schemas.cubes.contract import (
    Cube,
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubeResult,
)
from content_factory.services.cubes.adoption import (
    resolve_default_journal,
    resolve_default_provider,
)
from content_factory.services.cubes.registry import (
    CubeRegistry,
    available,
    default_registry,
    register,
    reset,
    resolve,
)
from content_factory.services.cubes.server_tracker import PassServerTracker
from content_factory.services.cubes.state import ItemStatePort
from content_factory.services.cubes.validation import validate_unique_items


def _validate_result(items: Sequence[CubeItem], result: object) -> CubeResult:
    """Check that *result* has exactly one valid outcome per input key."""
    if not isinstance(result, CubeResult):
        raise CubePermanentError("кубик вернул не CubeResult")
    expected = {item.key for item in items}
    seen: set[str] = set()
    for outcome in result.outcomes:
        if not isinstance(outcome, CubeOutcome):
            raise CubePermanentError("CubeResult содержит не CubeOutcome")
        if outcome.key in seen:
            raise CubePermanentError(f"дубль ключа {outcome.key!r} в CubeResult")
        if outcome.key not in expected:
            raise CubePermanentError(f"чужой ключ {outcome.key!r} в CubeResult")
        has_no_reason = outcome.reason is None or not outcome.reason.strip()
        if outcome.status is not CubeOutcomeStatus.OK and has_no_reason:
            raise CubePermanentError(f"исход {outcome.key!r} без причины")
        seen.add(outcome.key)
    missing = expected - seen
    if missing:
        listed = ", ".join(sorted(missing))
        raise CubePermanentError(f"нет исходов для ключей: {listed}")
    return result


def run_batch(
    cube: Cube,
    items: Sequence[CubeItem],
    config: Mapping[str, Any],
    *,
    context: CubeContext,
) -> CubeResult:
    """Execute one cube batch and enforce the input/output contract.

    An empty batch returns an empty result without invoking the cube.

    Raises:
        CubePermanentError: Input keys repeat or the cube result violates the
            contract.
        CubeTransientError: The cube reported a temporary batch failure.
    """
    validate_unique_items(items)
    if not items:
        return CubeResult(outcomes=())
    result = cube.run(tuple(items), config, context=context)
    return _validate_result(items, result)


def run_cube(
    name: str,
    items: Sequence[CubeItem],
    config: Mapping[str, Any],
    *,
    context: CubeContext,
    registry: CubeRegistry | None = None,
) -> CubeResult:
    """Resolve *name* in *registry* (or the process registry) and run its batch."""
    chosen = registry if registry is not None else default_registry()
    return run_batch(chosen.resolve(name), items, config, context=context)


__all__ = [
    "CubeError",
    "CubePermanentError",
    "CubeRegistry",
    "CubeTransientError",
    "ItemStatePort",
    "PassServerTracker",
    "available",
    "default_registry",
    "register",
    "reset",
    "resolve",
    "resolve_default_journal",
    "resolve_default_provider",
    "run_batch",
    "run_cube",
]
