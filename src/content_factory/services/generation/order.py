"""Planning of one generation order of N videos.

The plan is built before any database write: every video gets a random 12-hex
key, the length is drawn from the agreed 108..132 frame range and the seed is
derived from the key, so the same key always reproduces the same seed. Variants
are spread round-robin in declaration order, so the leftovers go to the first
variants (``N=10`` on four variants gives 3, 3, 2, 2). The order itself is
inserted as ``running`` with ``queued`` videos and no attempts; the caller owns
the commit.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from content_factory.exceptions.errors import SupplierError
from content_factory.schemas.database.port import Connection
from content_factory.schemas.generation.new_video import NewVideo
from content_factory.schemas.generation.order import GenOrder
from content_factory.schemas.generation.supplier_data import SupplierVariant
from content_factory.schemas.generation.video import GenVideo
from content_factory.services.generation.records import (
    _LENGTH_MAX,
    _LENGTH_MIN,
    _SEED_MAX,
    _SEED_MIN,
    new_video_key,
)
from content_factory.services.generation.store import create_order, order_videos
from content_factory.services.generation.supplier_data import load_supplier_data
from content_factory.utils.fields import positive_int


def seed_from_key(key: str) -> int:
    """Return the deterministic seed of one video key in ``1..2**48-1``."""
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % (_SEED_MAX - _SEED_MIN + 1) + _SEED_MIN


def plan_videos(variants: Sequence[SupplierVariant], count: int) -> tuple[NewVideo, ...]:
    """Build ``count`` videos, spreading them round-robin over the variants.

    Args:
        variants: Variants in declaration order; at least one is required.
        count: Number of videos, an integer of at least one.

    Returns:
        The planned videos in order; video ``i`` takes variant ``i % len``.

    Raises:
        ValueError: ``count`` is not an integer of at least one.
        SupplierError: The supplier declares no variants.
    """
    total = positive_int(count)
    if total is None:
        raise ValueError("количество роликов должно быть целым >= 1")
    declared = tuple(variants)
    if not declared:
        raise SupplierError("у поставщика нет вариантов")
    seen: set[str] = set()
    plans: list[NewVideo] = []
    for index in range(total):
        variant = declared[index % len(declared)]
        key = _new_key(seen)
        plans.append(
            NewVideo(
                variant_id=variant.id,
                prompt_key=variant.prompt_key,
                seed=seed_from_key(key),
                length_frames=_random_length(),
                key=key,
            )
        )
    return tuple(plans)


def plan_order(
    connection: Connection,
    *,
    data_dir: Path,
    supplier_id: str,
    count: int,
    source: str,
    now: datetime,
) -> tuple[GenOrder, tuple[GenVideo, ...]]:
    """Plan and insert one running order of ``count`` videos.

    The supplier data is loaded and validated first, so an unknown or broken
    supplier never writes a row. The order and its videos are inserted in one
    transaction and the commit is left to the caller.

    Args:
        connection: Open connection to the operational database.
        data_dir: Root of the runtime data directory, usually ``app_data``.
        supplier_id: Supplier that owns the run.
        count: Number of videos, an integer of at least one.
        source: ``manual`` or ``auto``.
        now: Creation moment.

    Returns:
        The created order and its videos in planning order.

    Raises:
        SupplierError: The supplier is missing, broken or declares no variants.
        ValueError: ``count`` or ``source`` is invalid.
    """
    data = load_supplier_data(data_dir, supplier_id)
    plans = plan_videos(data.variants, count)
    order = create_order(
        connection,
        supplier_id=data.supplier_id,
        requested=len(plans),
        source=source,
        videos=plans,
        now=now,
    )
    by_key = {video.key: video for video in order_videos(connection, order.id)}
    planned: list[GenVideo] = []
    for plan in plans:
        key = plan.key
        if key is None:
            raise RuntimeError("план ролика без ключа")
        planned.append(by_key[key])
    return order, tuple(planned)


def _new_key(seen: set[str]) -> str:
    """Return a random key not used by the current plan."""
    key = new_video_key()
    while key in seen:
        key = new_video_key()
    seen.add(key)
    return key


def _random_length() -> int:
    """Return a random video length in the agreed frame range."""
    return secrets.randbelow(_LENGTH_MAX - _LENGTH_MIN + 1) + _LENGTH_MIN
