"""Deterministic per-item seeds shared by the patch and comfy cubes."""

from __future__ import annotations

from content_factory.services.cubes.prompts import digest_index

SEED_MIN = 1
SEED_MAX = 2**48 - 1


def seed_in_range(
    seed_key: str,
    index: int,
    minimum: int = SEED_MIN,
    maximum: int = SEED_MAX,
    *,
    variant_id: str | None = None,
) -> int:
    """Return the deterministic seed of one item inside the bounds.

    A queue key restarts in every variant of a supplier, so the seed of an item
    row is derived from its variant and key: the same row always gets the same
    seed, while two variants never share one.
    """
    key = f"{variant_id}:{seed_key}" if variant_id else seed_key
    return minimum + digest_index(f"{key}:{index}:seed", maximum - minimum + 1)


__all__ = ["SEED_MAX", "SEED_MIN", "seed_in_range"]
