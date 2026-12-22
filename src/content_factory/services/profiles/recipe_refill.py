"""Queue refill for recipe profiles with a virtual ``generation`` goal.

A recipe profile has no legacy generation step, so its refill goal lives in
the stored ``step_settings(profile_id, "generation")`` row. Every content type
present among its recipe variants is checked separately: ready undelivered
stock (with the generated-title rule for shorts video) plus distinct pending
item keys must reach ``target`` when ready is at or below ``refill_at``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.item_store import STATUS_QUEUED, STATUS_RUNNING
from content_factory.db.steps import get_stored_settings
from content_factory.db.stock import count_ready
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.cubes.recipe import RecipeVariant
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.registry import ProfileInfo, ProfileType
from content_factory.schemas.steps.settings import StepMode, StepName
from content_factory.services.cubes.runner import EnqueueItem, enqueue_items
from content_factory.services.profiles.titles import title_policy
from content_factory.services.steps.catalog import profile_variants


def run_recipe_refill(
    connection: Connection,
    data_dir: Path,
    profiles: Iterable[ProfileInfo],
    *,
    now: datetime | None = None,
) -> int:
    """Refill recipe profile queues and return the number of created rows."""
    moment = now or datetime.now(UTC)
    db_path = data_dir / DB_DIR / DB_FILENAME
    created = 0
    for profile in sorted(profiles, key=lambda item: item.id):
        created += _refill_profile(connection, db_path, profile, moment)
    return created


def _refill_profile(
    connection: Connection,
    db_path: Path,
    profile: ProfileInfo,
    now: datetime,
) -> int:
    """Refill every content type of one recipe profile."""
    try:
        variants = profile_variants(profile)
    except ProfileError as ex:
        logger.bind(profile_id=profile.id, error=ex).warning(
            "Рецепт профиля {} пропущен при доборе: {}", profile.id, ex
        )
        return 0
    if not variants:
        return 0
    settings = get_stored_settings(connection, profile.id, StepName.GENERATION)
    if settings is None or settings.mode is not StepMode.AUTO:
        return 0
    if settings.target <= 0 or settings.refill_at < 0 or settings.refill_at >= settings.target:
        return 0
    created = 0
    for content_type in (ContentType.VIDEO, ContentType.PHOTO):
        typed = tuple(variant for variant in variants if variant.type is content_type)
        if not typed:
            continue
        created += _refill_type(
            connection,
            db_path,
            profile,
            variants,
            typed,
            content_type,
            target=settings.target,
            refill_at=settings.refill_at,
            now=now,
        )
    return created


def _refill_type(
    connection: Connection,
    db_path: Path,
    profile: ProfileInfo,
    all_variants: Sequence[RecipeVariant],
    typed: Sequence[RecipeVariant],
    content_type: ContentType,
    *,
    target: int,
    refill_at: int,
    now: datetime,
) -> int:
    """Refill one content type across its recipe variants."""
    ready = count_ready(
        connection,
        db_path,
        profile.id,
        needs_title=_needs_title(profile, content_type),
        content_type=content_type,
    )
    pending = pending_item_count(connection, profile.id, [variant.id for variant in typed])
    if ready > refill_at or ready + pending >= target:
        return 0
    deficit = target - ready - pending
    if deficit <= 0:
        return 0
    seq = next_recipe_seq(connection, profile.id, content_type.value) + 1
    assignments: dict[str, list[EnqueueItem]] = {variant.id: [] for variant in typed}
    for index in range(deficit):
        variant = typed[index % len(typed)]
        key = f"refill-{content_type.value}-{seq:06d}"
        assignments[variant.id].append(EnqueueItem(item_key=key, inputs={}))
        seq += 1
    created = 0
    for variant in typed:
        batch = assignments[variant.id]
        if not batch:
            continue
        report = enqueue_items(
            connection,
            profile.id,
            list(all_variants),
            batch,
            now,
            selected_variants=[variant.id],
        )
        created += report.created
    return created


def _needs_title(profile: ProfileInfo, content_type: ContentType) -> bool:
    """Return whether ready video stock of this profile needs a stored title."""
    if content_type is not ContentType.VIDEO or profile.profile_type is not ProfileType.SHORTS:
        return False
    try:
        return title_policy(profile.delivery.title).needs_generation
    except ProfileError:
        return False


def pending_item_count(
    connection: Connection,
    profile_id: str,
    variant_ids: Sequence[str],
) -> int:
    """Return distinct queued or running item keys of the selected variants."""
    if not variant_ids:
        return 0
    placeholders = ", ".join("?" for _ in variant_ids)
    row = connection.execute(
        f"""
        SELECT COUNT(DISTINCT item_key) FROM production_items
        WHERE profile_id = ? AND status IN (?, ?)
          AND variant_id IN ({placeholders})
        """,
        (profile_id, STATUS_QUEUED, STATUS_RUNNING, *variant_ids),
    ).fetchone()
    return 0 if row is None else int(row[0])


def next_recipe_seq(connection: Connection, profile_id: str, content_type: str) -> int:
    """Return the largest existing recipe refill suffix for the type."""
    rows = connection.execute(
        """
        SELECT DISTINCT item_key FROM production_items
        WHERE profile_id = ? AND item_key LIKE ?
        """,
        (profile_id, f"refill-{content_type}-%"),
    ).fetchall()
    pattern = re.compile(rf"^refill-{re.escape(content_type)}-(\d+)$")
    largest = 0
    for row in rows:
        match = pattern.fullmatch(str(row[0]))
        if match is not None:
            largest = max(largest, int(match.group(1)))
    return largest


__all__ = [
    "next_recipe_seq",
    "pending_item_count",
    "run_recipe_refill",
]
