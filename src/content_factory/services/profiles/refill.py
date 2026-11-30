"""Pure refill decision for generator profiles.

The decision never touches the database or the network: the flow reads the
settings and stock counters and hands them here, so the choice of the first
profile and content type to refill stays a small function with its own tests.
Profiles are walked in id order; within one profile video is checked before
photo, so a photo batch never starves behind a video shortfall of another
profile: the earlier profile gets its photo tick as soon as its own video is
full.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from loguru import logger

from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.profiles.decision import RefillDecision
from content_factory.schemas.profiles.registry import ProfileInfo
from content_factory.schemas.steps.settings import StepMode, StepSettings


def decide_refill(
    profiles: Iterable[ProfileInfo],
    settings: Mapping[str, StepSettings],
    stock: Mapping[str, int],
    photo_stock: Mapping[str, int],
) -> RefillDecision | None:
    """Choose the first profile and content type that need a refill.

    Profiles are checked in id order, and within one profile video comes
    before photo. Only an ``auto`` step with a positive video goal takes part;
    a profile without settings, in ``manual`` or with ``target = 0`` does not.
    A type is chosen only when the profile declares it in ``outputs``, the
    available count is at or below its threshold and the goal is still above
    that count. Invalid settings are logged and skip that type of the
    profile, while its other type is still considered.

    Args:
        profiles: Profiles of the registry, in any order.
        settings: Step settings keyed by profile id. A missing id means the
            profile takes no part.
        stock: Available video count keyed by profile id; a missing id counts
            as zero.
        photo_stock: Available photo count keyed by profile id; a missing id
            counts as zero.

    Returns:
        The decision for the first eligible profile and type, or ``None``
        when no profile needs a refill.
    """
    for profile in sorted(profiles, key=lambda item: item.id):
        override = settings.get(profile.id)
        if override is None or override.mode is not StepMode.AUTO or override.target <= 0:
            continue
        for content_type, available in (
            (ContentType.VIDEO, stock),
            (ContentType.PHOTO, photo_stock),
        ):
            if content_type not in profile.outputs:
                continue
            decision = _decision(profile, override, available, content_type)
            if decision is not None:
                return decision
    return None


def _decision(
    profile: ProfileInfo,
    settings: StepSettings,
    available: Mapping[str, int],
    content_type: ContentType,
) -> RefillDecision | None:
    """Return the decision for one profile and type, if it needs a refill."""
    limits = _limits(profile.id, settings, content_type)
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
        content_type=content_type,
    )


def _limits(
    profile_id: str,
    settings: StepSettings,
    content_type: ContentType,
) -> tuple[int, int] | None:
    """Return the effective goal and threshold of one type, or ``None`` if off.

    A zero photo goal is the normal off state and stays silent; a zero goal
    with a non-zero threshold and any other invalid pair are logged.
    """
    if content_type is ContentType.VIDEO:
        target = settings.target
        refill_at = settings.refill_at
    else:
        target = settings.photo_target
        refill_at = settings.photo_refill_at
        if target == 0:
            if refill_at != 0:
                _invalid(profile_id, content_type, target, refill_at)
            return None
    if target < 1 or refill_at < 0 or refill_at >= target:
        _invalid(profile_id, content_type, target, refill_at)
        return None
    return target, refill_at


def _invalid(
    profile_id: str,
    content_type: ContentType,
    target: int,
    refill_at: int,
) -> None:
    """Log invalid step settings of one profile and type."""
    logger.bind().warning(
        "Настройки добора {} профиля {} некорректны: target={}, refill_at={}; тип пропущен",
        content_type.value,
        profile_id,
        target,
        refill_at,
    )


__all__ = ["RefillDecision", "decide_refill"]
