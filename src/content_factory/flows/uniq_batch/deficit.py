"""Target deficit of one scheduled uniq pass."""

from __future__ import annotations

from typing import TYPE_CHECKING

from content_factory.db import uniq

if TYPE_CHECKING:
    from datetime import datetime

    from content_factory.schemas.database.port import Connection
    from content_factory.schemas.steps.settings import StepSettings


def deficit(
    connection: Connection,
    settings: StepSettings,
    profile_id: str,
    *,
    stock: int,
    active_claims: int,
    in_flight: int,
    now: datetime,
) -> int:
    """Return how many copies one scheduled pass may start.

    The deficit subtracts active claims to avoid planning duplicate copies.
    When active claims already cover the target, a retry claim that fills it
    would otherwise wait forever: the pass then resumes existing resumable
    claims instead of returning idle. That pass takes over claims and never
    creates a new copy, so the target stays a hard limit. In-flight items
    already own their slots and are not doubled by the pass.

    Args:
        connection: Open connection to the operational database.
        settings: Effective settings of the uniq step.
        profile_id: Profile identifier such as ``uniq/shorts_ru``.
        stock: Ready stock of the profile.
        active_claims: Claims that still hold a slot of the target.
        in_flight: Items of the profile that already wait in a local queue.
        now: Current aware UTC time used for the claim leases.

    Returns:
        The number of copies the pass may start; zero means nothing to do.
    """
    count = max(0, settings.target - stock - active_claims - in_flight)
    if count or stock >= settings.target:
        return count
    capacity = max(0, settings.target - stock - in_flight)
    return min(uniq.count_resumable_claims(connection, profile_id, now), capacity)


__all__ = ["deficit"]
