"""Pure refill decision for production profiles.

The decision never touches the database or the network: the flow reads the
settings and stock counters and hands them here, so the choice of the first
profile to refill stays a small function with its own tests. A profile has
exactly one content type and one goal pair, so each eligible profile is
checked once. Only a generation or programmatic profile with a ``generation``
block takes part; a uniqueization profile never does.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from loguru import logger

from content_factory.schemas.profiles.decision import RefillDecision
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileInfo,
)
from content_factory.schemas.steps.settings import StepMode, StepSettings

_REFILL_METHODS = frozenset({ProductionMethod.GENERATION, ProductionMethod.PROGRAMMATIC})


def decide_refill(
    profiles: Iterable[ProfileInfo],
    settings: Mapping[str, StepSettings],
    stock: Mapping[str, int],
) -> RefillDecision | None:
    """Choose the first profile that needs a refill.

    Profiles are checked in id order. Only an ``auto`` step with a positive
    goal takes part; a profile without settings, in ``manual`` or with
    ``target = 0`` does not. A profile must be a generation or programmatic
    one with the ``generation`` block; its single content type is read from
    the profile type.

    Args:
        profiles: Profiles of the registry, in any order.
        settings: Step settings keyed by profile id. A missing id means the
            profile takes no part.
        stock: Available content count keyed by profile id; a missing id
            counts as zero.

    Returns:
        The decision for the first eligible profile, or ``None`` when no
        profile needs a refill.
    """
    for profile in sorted(profiles, key=lambda item: item.id):
        if not _can_generate(profile):
            continue
        override = settings.get(profile.id)
        if override is None or override.mode is not StepMode.AUTO or override.target <= 0:
            continue
        decision = _decision(profile, override, stock)
        if decision is not None:
            return decision
    return None


def _can_generate(profile: ProfileInfo) -> bool:
    """Return whether the profile belongs to the generation lane."""
    return profile.method in _REFILL_METHODS and PipelineBlock.GENERATION in profile.pipeline


def _decision(
    profile: ProfileInfo,
    settings: StepSettings,
    available: Mapping[str, int],
) -> RefillDecision | None:
    """Return the decision for one profile, if it needs a refill."""
    limits = _limits(profile.id, settings)
    if limits is None:
        return None
    target, refill_at = limits
    count = available.get(profile.id, 0)
    if count > refill_at or target <= count:
        return None
    return RefillDecision(
        profile_id=profile.id,
        count=target - count,
        target=target,
        refill_at=refill_at,
        content_type=next(iter(profile.outputs)),
    )


def _limits(profile_id: str, settings: StepSettings) -> tuple[int, int] | None:
    """Return the goal and threshold of one profile, or ``None`` if invalid."""
    target = settings.target
    refill_at = settings.refill_at
    if target < 1 or refill_at < 0 or refill_at >= target:
        _invalid(profile_id, target, refill_at)
        return None
    return target, refill_at


def _invalid(profile_id: str, target: int, refill_at: int) -> None:
    """Log invalid step settings of one profile."""
    logger.bind().warning(
        "Настройки добора профиля {} некорректны: target={}, refill_at={}; профиль пропущен",
        profile_id,
        target,
        refill_at,
    )


__all__ = ["RefillDecision", "decide_refill"]
